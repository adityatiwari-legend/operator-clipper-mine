"""Secret store: the OS keychain (via `keyring`) with a 0600 file fallback. Secrets only ever go IN through the
page or the CLI and are only read by code; nothing here returns them to a person or a log.

Names: google:client_secret (the Desktop-app JSON text), youtube:<account_id> (google-auth authorized-user JSON),
meta:<connection_id> (the access token), key:youtube_api, anthropic:api_key.

Backend choice: [security] secret_backend = auto | keychain | file (auto = keychain when the `keyring` package has a
working backend, else file). The env var CLIPPER_SECRETS=file forces the file backend (tests, headless servers).
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

from .platform_utils import is_windows, replace_file, secure_chmod

log = logging.getLogger("clipper.secrets")

DEFAULT_SERVICE = "operator-clipper"
KEYCHAIN_MAX_CHARS_WINDOWS = 1200
_lock = threading.RLock()
_state: dict = {"service": DEFAULT_SERVICE, "pref": "auto", "dir": None}
_backend_cache: dict = {}
_known: set[str] = set()          # secret values seen in this process (scrub masks all of them)
_NAME_OK = re.compile(r"^[A-Za-z0-9._:\-]{1,120}$")


class SecretError(RuntimeError):
    pass


def configure(cfg=None, service: str | None = None, pref: str | None = None, directory=None) -> None:
    """Point the store at a config's [security] section and data dir. Called by config.load(); cheap and idempotent."""
    with _lock:
        sec = getattr(cfg, "security", None)
        _state["service"] = service or str(getattr(sec, "keyring_service", "") or DEFAULT_SERVICE)
        _state["pref"] = pref or str(getattr(sec, "secret_backend", "") or "auto")
        if directory is not None:
            _state["dir"] = Path(directory)
        elif cfg is not None:
            _state["dir"] = Path(cfg.data_dir) / "secrets"
        _backend_cache.clear()


def _dir() -> Path:
    if _state["dir"] is None:
        from . import config as C
        _state["dir"] = C.data_dir() / "secrets"
    return Path(_state["dir"])


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_OK.match(name):
        raise SecretError("bad secret name")
    return name


# ---------------------------------------------------------------- backend selection
def _keyring_ok():
    """The keyring module when it has a usable backend, else None. A read probe only: never creates an item."""
    try:
        import keyring
        from keyring.backends import fail
        kr = keyring.get_keyring()
        if isinstance(kr, fail.Keyring):
            return None
        keyring.get_password(_state["service"], "__probe__")
        return keyring
    except Exception as e:  # noqa: BLE001  (no backend, locked keychain, import error)
        log.info("keychain not usable (%s): using the file backend", e.__class__.__name__)
        return None


def backend() -> str:
    """"keychain" or "file" for this process."""
    with _lock:
        key = (_state["service"], _state["pref"], os.environ.get("CLIPPER_SECRETS", ""))
        if _backend_cache.get("key") == key:
            return _backend_cache["value"]
        pref = _state["pref"]
        if os.environ.get("CLIPPER_SECRETS", "").strip().lower() == "file" or pref == "file":
            val = "file"
        else:
            val = "keychain" if _keyring_ok() is not None else "file"
            if val == "file" and pref == "keychain":
                raise SecretError("secret_backend is 'keychain' but no OS keychain is available")
        _backend_cache.update(key=key, value=val)
        return val


# ---------------------------------------------------------------- file backend
def _fname(name: str) -> Path:
    return _dir() / (re.sub(r"[^A-Za-z0-9._-]", "_", _check_name(name)) + ".secret")


def _file_get(name: str) -> str | None:
    try:
        return _fname(name).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None


def _file_set(name: str, value: str) -> None:
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    secure_chmod(d, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".w-", suffix=".tmp", dir=str(d))
    try:
        if hasattr(os, "fchmod") and not is_windows():   # mkstemp already creates 0600 on POSIX
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, _fname(name))
        secure_chmod(_fname(name), 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _file_delete(name: str) -> None:
    try:
        _fname(name).unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- public API
def _remember(value: str | None) -> None:
    """Remember the secret and any string leaves inside JSON secrets so scrub() can mask them anywhere."""
    if not value:
        return
    vals = {value}
    try:
        d = json.loads(value)

        def walk(x):
            if isinstance(x, dict):
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
            elif isinstance(x, str) and len(x) >= 12:
                vals.add(x)
        walk(d)
    except ValueError:
        pass
    with _lock:
        _known.update(v for v in vals if len(v) >= 8)


def get(name: str) -> str | None:
    with _lock:
        _check_name(name)
        if backend() == "keychain":
            import keyring
            v = keyring.get_password(_state["service"], name)
            if v is None:           # large values and keychain write failures are kept in the file backend (see set())
                v = _file_get(name)
        else:
            v = _file_get(name)
    _remember(v)
    return v


def set(name: str, value: str) -> None:  # noqa: A001  (spec'd API name)
    if not isinstance(value, str) or not value:
        raise SecretError("empty secret")
    with _lock:
        _check_name(name)
        if backend() == "keychain":
            import keyring
            if is_windows() and len(value) > KEYCHAIN_MAX_CHARS_WINDOWS:
                # Windows Credential Manager caps a credential at 2560 bytes (about 1280 UTF-16 characters)
                _file_set(name, value)
                try:
                    keyring.delete_password(_state["service"], name)
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    keyring.set_password(_state["service"], name, value)
                    _file_delete(name)
                except Exception as e:  # noqa: BLE001  (locked keychain, size limit, backend quirk)
                    log.warning("keychain write failed (%s): keeping this secret in the 0600 file store", e.__class__.__name__)
                    _file_set(name, value)
        else:
            _file_set(name, value)
    _remember(value)


def delete(name: str) -> None:
    with _lock:
        _check_name(name)
        if backend() == "keychain":
            import keyring
            try:
                keyring.delete_password(_state["service"], name)
            except keyring.errors.PasswordDeleteError:
                pass
        _file_delete(name)


def has(name: str) -> bool:
    try:
        return get(name) is not None
    except SecretError:
        return False


def prime(names) -> None:
    """Load these secrets so scrub() knows their values (diagnostics, error paths)."""
    for n in names or []:
        try:
            get(n)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- masking
def _tail(v: str) -> str:
    return "…" + v[-4:] if len(v) >= 12 else "…"


def mask(text, *values) -> str:
    """Replace each given secret value in text by "…<last4>"."""
    t = str(text)
    for v in sorted({x for x in values if x}, key=len, reverse=True):
        if isinstance(v, str) and v in t:
            t = t.replace(v, _tail(v))
    return t


_SHAPES = [
    re.compile(r"ya29\.[A-Za-z0-9_\-\.]{10,}"),                    # Google access tokens
    re.compile(r"\b1//[A-Za-z0-9_\-]{20,}"),                       # Google refresh tokens
    re.compile(r"GOCSPX-[A-Za-z0-9_\-]{10,}"),                     # Google OAuth client secrets
    re.compile(r"\bEAA[A-Za-z0-9]{20,}"),                          # Meta access tokens
    re.compile(r"\bIG[A-Za-z0-9_\-]{30,}"),                        # Instagram tokens
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),                     # Anthropic keys
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),                        # Google API keys
]
_KV = [
    re.compile(r"((?:access_token|refresh_token|client_secret|input_token|code|token)=)[^&\s\"']{6,}", re.I),
    re.compile(r"(\"(?:access_token|refresh_token|client_secret|token|id_token)\"\s*:\s*\")[^\"]{6,}(\")", re.I),
    re.compile(r"\b(Bearer|OAuth)\s+[^\s\"']{6,}", re.I),
]


def _shape_sub(m):
    s = m.group(0)
    return _tail(s)


def scrub(text) -> str:
    """Mask every secret value this process knows plus anything shaped like a token. Safe to call on any string."""
    t = str(text)
    with _lock:
        known = sorted(_known, key=len, reverse=True)
    for v in known:
        if v in t:
            t = t.replace(v, _tail(v))
    for rx in _SHAPES:
        t = rx.sub(_shape_sub, t)
    t = _KV[0].sub(lambda m: m.group(1) + "…", t)
    t = _KV[1].sub(lambda m: m.group(1) + "…" + m.group(2), t)
    t = _KV[2].sub(lambda m: m.group(1) + " …", t)
    return t


def forget_all_known() -> None:
    """Tests only."""
    with _lock:
        _known.clear()
