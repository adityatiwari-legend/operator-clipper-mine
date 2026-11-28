"""Accounts registry: any number of YouTube channels and Instagram accounts, each with its own mode, limits and
criteria. File: data/accounts.json (no secrets in it: each account only names its secret in the secret store).

Also holds the one-time migration from the old config.toml + token files, and the small runtime-state file
(data/accounts_state.json) that the watcher writes and the review page reads (errors, pauses, next post time).
"""
from __future__ import annotations

import builtins
import copy
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config as C
from . import secrets
from .platform_utils import lock_fd, secure_chmod, unlock_fd

log = logging.getLogger("clipper.accounts")

FILE, STATE_FILE, LOCK_FILE = "accounts.json", "accounts_state.json", "accounts.lock"
CEILING = {"youtube": 100, "instagram": 100}     # platform ceilings per 24 h (Video Uploads bucket / Meta publishing limit)
LAYOUTS = ("stack", "headline", "meme")
ORIGINS = ("live", "vod")
PRIVACY = ("public", "unlisted", "private")
MODES = ("manual", "auto")
SCOPE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_READONLY = "https://www.googleapis.com/auth/youtube.readonly"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_lock = threading.RLock()
_list = builtins.list        # this module defines its own list()
_held = threading.local()
_cache: dict = {}     # path -> (mtime_ns, data)


class AccountError(ValueError):
    """Validation / lookup problem with a message fit to show on the page."""


# ---------------------------------------------------------------- file access
def path(cfg) -> Path:
    return Path(cfg.data_dir) / FILE


def state_path(cfg) -> Path:
    return Path(cfg.data_dir) / STATE_FILE


def stamp(cfg) -> int:
    """mtime of accounts.json (0 when absent): the hot-reload change detector."""
    try:
        return path(cfg).stat().st_mtime_ns
    except OSError:
        return 0


def exists(cfg) -> bool:
    return path(cfg).exists()


def _empty() -> dict:
    return {"version": 1, "accounts": [], "connections": []}


def load(cfg) -> dict:
    """The registry (a private copy), cached by mtime. A missing or unreadable file gives an empty registry."""
    p = path(cfg)
    try:
        mt = p.stat().st_mtime_ns
    except OSError:
        return _empty()
    with _lock:
        hit = _cache.get(str(p))
        if hit and hit[0] == mt:
            return copy.deepcopy(hit[1])
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("accounts.json unreadable (%s)", e.__class__.__name__)
            return _empty()
        if not isinstance(data, dict):
            return _empty()
        data.setdefault("version", 1)
        data.setdefault("accounts", [])
        data.setdefault("connections", [])
        _cache[str(p)] = (mt, data)
        return copy.deepcopy(data)


def save(cfg, data: dict) -> None:
    """Atomic write (0600). Writers should use _mutate() so concurrent edits do not lose each other."""
    p = path(cfg)
    C.write_json_atomic(p, data)
    secure_chmod(p, 0o600)
    with _lock:
        _cache.pop(str(p), None)


class _FileLock:
    """Cross-process lock for read-modify-write of accounts.json (review server and watcher are separate processes).
    Re-entrant within a thread."""

    def __init__(self, cfg):
        self.p = Path(cfg.data_dir) / LOCK_FILE

    def __enter__(self):
        depth = getattr(_held, "depth", 0)
        _held.depth = depth + 1
        if depth == 0:
            self.p.parent.mkdir(parents=True, exist_ok=True)
            self.f = open(self.p, "a")
            lock_fd(self.f, exclusive=True)
            _held.f = self.f
        _lock.acquire()
        return self

    def __exit__(self, *a):
        _lock.release()
        _held.depth -= 1
        if _held.depth == 0:
            f = _held.f
            unlock_fd(f)
            f.close()


def _mutate(cfg, fn):
    with _FileLock(cfg):
        data = load(cfg)
        out = fn(data)
        save(cfg, data)
        return out


def get(cfg, account_id: str) -> dict | None:
    for a in load(cfg)["accounts"]:
        if a["id"] == account_id:
            return a
    return None


def list(cfg, platform: str | None = None) -> list[dict]:  # noqa: A001  (spec'd name)
    return [a for a in load(cfg)["accounts"] if platform in (None, a.get("platform"))]


def connection(cfg, conn_id: str) -> dict | None:
    for c in load(cfg)["connections"]:
        if c["id"] == conn_id:
            return c
    return None


def connections(cfg) -> list[dict]:
    return load(cfg)["connections"]


def secret_names(cfg) -> list[str]:
    data = load(cfg)
    names = {a.get("secret") for a in data["accounts"]} | {c.get("secret") for c in data["connections"]}
    names |= {"google:client_secret", "key:youtube_api", "anthropic:api_key"}
    return sorted(n for n in names if n)


def acct_connection(cfg, acct: dict) -> dict | None:
    return connection(cfg, acct["connection"]) if acct.get("connection") else None


# ---------------------------------------------------------------- defaults and validation
def _slug(s: str, fallback: str = "x") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")
    return s[:40] or fallback


def _defaults(cfg, platform: str) -> dict:
    """Limits/criteria for a new account, taken from the old [youtube] / [instagram] keys (now just defaults)."""
    if platform == "youtube":
        y = cfg.youtube
        limits = {"posts_per_day": min(int(y.max_uploads_per_day), CEILING["youtube"]),
                  "min_gap_min": float(y.min_minutes_between_posts),
                  "max_gap_min": float(max(y.min_minutes_between_posts, getattr(y, "max_minutes_between_posts", y.min_minutes_between_posts))),
                  "quiet_hours": str(y.quiet_hours or ""), "quiet_tz": str(y.quiet_tz),
                  "per_streamer_daily": int(y.per_streamer_daily_cap),
                  "ramp": [min(int(x), CEILING["youtube"]) for x in (getattr(y, "ramp_caps", []) or [])],
                  "ramp_start": str(getattr(y, "ramp_start", "") or "")}
        crit = {"min_score": float(y.min_score_autopost), "bangers_only": False, "streamers": [], "langs": [],
                "exclude_langs": [], "layouts": [], "origins": _list(ORIGINS), "max_age_hours": float(y.max_age_hours),
                "skip_if_on_platform": True}
        return {"limits": limits, "criteria": crit,
                "youtube": {"privacy": str(y.privacy), "category_id": str(y.category_id),
                            "default_language": str(getattr(y, "default_language", "en"))}}
    g = cfg.instagram
    limits = {"posts_per_day": min(int(g.max_posts_per_day), CEILING["instagram"]),
              "min_gap_min": float(g.min_minutes_between_posts),
              "max_gap_min": float(max(g.min_minutes_between_posts, getattr(g, "max_minutes_between_posts", g.min_minutes_between_posts))),
              "quiet_hours": str(g.quiet_hours or ""), "quiet_tz": str(g.quiet_tz),
              "per_streamer_daily": int(g.per_streamer_daily_cap), "ramp": [], "ramp_start": ""}
    crit = {"min_score": float(g.min_score_autopost), "bangers_only": False, "streamers": [], "langs": [],
            "exclude_langs": [], "layouts": [], "origins": _list(ORIGINS), "max_age_hours": float(g.max_age_hours),
            "skip_if_on_platform": True}
    return {"limits": limits, "criteria": crit, "instagram": {"share_to_feed": bool(g.share_to_feed)}}


def _num(v, name, lo, hi, integer=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise AccountError(f"{name} must be a number")
    if integer and float(v) != int(v):
        raise AccountError(f"{name} must be a whole number")
    if not (lo <= v <= hi):
        raise AccountError(f"{name} must be between {lo} and {hi}")
    return int(v) if integer else float(v)


def _strlist(v, name, maxn=60):
    if not isinstance(v, _list) or len(v) > maxn:
        raise AccountError(f"{name} must be a list of up to {maxn} short texts")
    out = []
    for x in v:
        if not isinstance(x, str) or not x.strip() or len(x.strip()) > 60:
            raise AccountError(f"{name} entries must be short, non-empty text")
        out.append(x.strip())
    return out


def _quiet(v):
    if not isinstance(v, str):
        raise AccountError("quiet_hours must be text like 03:00-07:00, or empty")
    v = v.strip()
    if not v:
        return ""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", v)
    if not m or int(m.group(1)) > 23 or int(m.group(3)) > 23 or int(m.group(2)) > 59 or int(m.group(4)) > 59:
        raise AccountError("quiet_hours must look like 03:00-07:00 (24 hour clock), or be empty")
    return f"{int(m.group(1)):02d}:{m.group(2)}-{int(m.group(3)):02d}:{m.group(4)}"


def _tz(v):
    if not isinstance(v, str) or not v.strip():
        raise AccountError("quiet_tz must be a time zone name like America/New_York")
    try:
        ZoneInfo(v.strip())
    except Exception:  # noqa: BLE001
        raise AccountError(f"unknown time zone {v!r} (use a name like America/New_York)") from None
    return v.strip()


def _clean_limits(platform: str, cur: dict, patch: dict) -> dict:
    ceil = CEILING[platform]
    out = dict(cur)
    for k, v in patch.items():
        if k == "posts_per_day":
            out[k] = _num(v, "posts_per_day", 1, ceil, integer=True)
        elif k in ("min_gap_min", "max_gap_min"):
            out[k] = float(_num(v, k, 0, 1440))
        elif k == "per_streamer_daily":
            out[k] = _num(v, k, 1, 1000, integer=True)
        elif k == "quiet_hours":
            out[k] = _quiet(v)
        elif k == "quiet_tz":
            out[k] = _tz(v)
        elif k == "ramp":
            if not isinstance(v, _list) or len(v) > 8:
                raise AccountError("ramp must be a list of up to 8 daily limits (week 1, week 2, ...)")
            out[k] = [_num(x, "ramp entry", 1, ceil, integer=True) for x in v]
        elif k == "ramp_start":
            if not isinstance(v, str):
                raise AccountError("ramp_start must be a date YYYY-MM-DD or empty")
            v = v.strip()
            if v:
                try:
                    datetime.strptime(v, "%Y-%m-%d")
                except ValueError:
                    raise AccountError("ramp_start must be a date like 2026-12-01, or empty") from None
            out[k] = v
        else:
            raise AccountError(f"unknown limit: {k}")
    if float(out["min_gap_min"]) > float(out["max_gap_min"]):
        raise AccountError("min_gap_min cannot be larger than max_gap_min")
    return out


def _clean_criteria(cur: dict, patch: dict) -> dict:
    out = dict(cur)
    for k, v in patch.items():
        if k == "min_score":
            out[k] = float(_num(v, k, 0, 10))
        elif k == "max_age_hours":
            out[k] = float(_num(v, k, 0.5, 24 * 90))
        elif k in ("bangers_only", "skip_if_on_platform"):
            if not isinstance(v, bool):
                raise AccountError(f"{k} must be true or false")
            out[k] = v
        elif k in ("streamers",):
            out[k] = _strlist(v, k)
        elif k in ("langs", "exclude_langs"):
            out[k] = [x.lower() for x in _strlist(v, k, 20)]
        elif k == "layouts":
            vals = _strlist(v, k, 10)
            bad = [x for x in vals if x not in LAYOUTS]
            if bad:
                raise AccountError(f"layouts must be from {', '.join(LAYOUTS)} (got {bad[0]!r})")
            out[k] = vals
        elif k == "origins":
            vals = _strlist(v, k, 4)
            bad = [x for x in vals if x not in ORIGINS]
            if bad or not vals:
                raise AccountError(f"origins must be one or both of {', '.join(ORIGINS)}")
            out[k] = vals
        else:
            raise AccountError(f"unknown criterion: {k}")
    return out


def watermark_of(acct: dict) -> dict:
    """The account's watermark override with defaults filled in: {"enabled": True, "text": ""}."""
    w = acct.get("watermark") if isinstance(acct.get("watermark"), dict) else {}
    return {"enabled": w.get("enabled", True) is not False, "text": str(w.get("text") or "")[:40]}


def validate_patch(cfg, acct: dict, patch: dict) -> dict:
    """Return the account with `patch` applied and validated. Raises AccountError with a clear message."""
    if not isinstance(patch, dict):
        raise AccountError("patch must be an object")
    allowed = {"name", "enabled", "mode", "limits", "criteria", "youtube", "instagram", "watermark"}
    extra = sorted(set(patch) - allowed)
    if extra:
        raise AccountError(f"cannot change: {', '.join(extra)}")
    new = copy.deepcopy(acct)
    plat = new["platform"]
    if "name" in patch:
        n = patch["name"]
        if not isinstance(n, str) or not n.strip() or len(n.strip()) > 80:
            raise AccountError("name must be 1 to 80 characters")
        new["name"] = " ".join(n.split())
    if "enabled" in patch:
        if not isinstance(patch["enabled"], bool):
            raise AccountError("enabled must be true or false")
        new["enabled"] = patch["enabled"]
    if "mode" in patch:
        if patch["mode"] not in MODES:
            raise AccountError("mode must be manual or auto")
        new["mode"] = patch["mode"]
    if "limits" in patch:
        if not isinstance(patch["limits"], dict):
            raise AccountError("limits must be an object")
        new["limits"] = _clean_limits(plat, new.get("limits") or {}, patch["limits"])
    if "criteria" in patch:
        if not isinstance(patch["criteria"], dict):
            raise AccountError("criteria must be an object")
        new["criteria"] = _clean_criteria(new.get("criteria") or {}, patch["criteria"])
    if "youtube" in patch:
        if plat != "youtube" or not isinstance(patch["youtube"], dict):
            raise AccountError("youtube settings only apply to YouTube accounts")
        y = dict(new.get("youtube") or {})
        for k, v in patch["youtube"].items():
            if k == "privacy":
                if v not in PRIVACY:
                    raise AccountError("privacy must be public, unlisted or private")
                y[k] = v
            elif k == "category_id":
                if not isinstance(v, (str, int)) or not re.fullmatch(r"\d{1,3}", str(v)):
                    raise AccountError("category_id must be a number such as 20")
                y[k] = str(v)
            elif k == "default_language":
                if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", v.strip()):
                    raise AccountError("default_language must look like en or pt-BR")
                y[k] = v.strip()
            else:
                raise AccountError(f"unknown YouTube setting: {k}")
        new["youtube"] = y
    if "instagram" in patch:
        if plat != "instagram" or not isinstance(patch["instagram"], dict):
            raise AccountError("instagram settings only apply to Instagram accounts")
        g = dict(new.get("instagram") or {})
        for k, v in patch["instagram"].items():
            if k != "share_to_feed" or not isinstance(v, bool):
                raise AccountError("only share_to_feed (true or false) can be set")
            g[k] = v
        new["instagram"] = g
    if "watermark" in patch:
        w = patch["watermark"]
        if not isinstance(w, dict):
            raise AccountError("watermark must be an object")
        cur = dict(watermark_of(new))
        for k, v in w.items():
            if k == "enabled":
                if not isinstance(v, bool):
                    raise AccountError("watermark enabled must be true or false")
                cur[k] = v
            elif k == "text":
                if not isinstance(v, str):
                    raise AccountError("watermark text must be text")
                t = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", v).split())
                if len(t) > 40:
                    raise AccountError("watermark text must be 40 characters or fewer")
                cur[k] = t
            else:
                raise AccountError(f"unknown watermark setting: {k}")
        new["watermark"] = cur
    # re-validate the whole limits block so a changed ceiling or old file cannot leave a bad combination
    new["limits"] = _clean_limits(plat, {**_defaults(cfg, plat)["limits"], **(new.get("limits") or {})}, {})
    return new


def warnings_for(acct: dict) -> list[str]:
    """Advice, never enforced."""
    out = []
    lim = acct.get("limits") or {}
    ppd, gap = lim.get("posts_per_day") or 0, lim.get("min_gap_min")
    if acct.get("platform") == "youtube":
        if ppd > 15:
            out.append("More than 15 posts a day: new channels posting this often can look automated.")
        if gap is not None and gap < 20:
            out.append("A gap under 20 minutes between posts can look automated.")
    elif acct.get("platform") == "instagram":
        if ppd > 10:
            out.append("More than 10 posts a day on Instagram can look automated and reduce reach.")
        if gap is not None and gap < 60:
            out.append("A gap under 60 minutes between Instagram posts can look automated.")
    return out


# ---------------------------------------------------------------- state without network
def _runtime_read(cfg) -> dict:
    try:
        d = json.loads(state_path(cfg).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def runtime(cfg, account_id: str) -> dict:
    """{error, paused_until, paused_reason, next_post_wall, updated}: written by the watcher's account workers."""
    return dict(_runtime_read(cfg).get(account_id) or {})


def set_runtime(cfg, account_id: str, **kw) -> None:
    """Merge keys into this account's runtime record; None removes a key. Writes only when something changed."""
    with _FileLock(cfg):
        d = _runtime_read(cfg)
        cur = dict(d.get(account_id) or {})
        before = dict(cur)
        for k, v in kw.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = v
        if cur == before:
            return
        cur["updated"] = time.time()
        d[account_id] = cur
        if not cur.keys() - {"updated"}:
            d.pop(account_id, None)
        C.write_json_atomic(state_path(cfg), d)


def clear_runtime(cfg, account_id: str) -> None:
    with _FileLock(cfg):
        d = _runtime_read(cfg)
        if d.pop(account_id, None) is not None:
            C.write_json_atomic(state_path(cfg), d)


def login_days_left(cfg, acct: dict, now: float | None = None) -> float | None:
    """YouTube only: days until a Testing-mode Google login would expire ([youtube] login_expiry_days; None = unknown
    or not applicable). Advisory: it never blocks posting, Google decides when a sign-in really stops working."""
    days = float(getattr(cfg.youtube, "login_expiry_days", 0) or 0)
    at = acct.get("auth_at")
    if acct.get("platform") != "youtube" or days <= 0 or not at:
        return None
    return round(days - ((now or time.time()) - float(at)) / 86400.0, 2)


def state(cfg, acct: dict, now: float | None = None) -> str:
    """connected | not_connected | expired | error. Local checks only; test() is the network check.
    "expired" is only reported for Instagram tokens with a known expiry; a YouTube sign-in is "error" once Google
    has rejected it."""
    now = now or time.time()
    if not acct.get("secret") or not secrets.has(acct["secret"]):
        return "not_connected"
    if acct["platform"] == "instagram":
        conn = acct_connection(cfg, acct)
        if not conn or not secrets.has(conn.get("secret") or ""):
            return "not_connected"
        exp = conn.get("expires")
        if exp and float(exp) <= now:
            return "expired"
    if runtime(cfg, acct["id"]).get("error"):
        return "error"
    return "connected"


# ---------------------------------------------------------------- add / update / remove
def _unique_id(existing: set[str], want: str) -> str:
    if want not in existing:
        return want
    i = 2
    while f"{want}-{i}" in existing:
        i += 1
    return f"{want}-{i}"


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def add_youtube(cfg, *, name: str, remote_id: str = "", handle: str = "", credentials_json: str | None = None,
                scopes: list[str] | None = None, account_id: str | None = None, mode: str = "manual",
                enabled: bool = True, overrides: dict | None = None, store_secret: bool = True) -> dict:
    """Create (or, for an existing id, reconnect) a YouTube account. credentials_json goes to the secret store."""
    def work(data):
        existing = {a["id"] for a in data["accounts"]}
        aid = account_id or _unique_id(existing, "yt-" + _slug(name or handle or "channel", "channel"))
        if not ID_RE.match(aid):
            raise AccountError("bad account id")
        d = _defaults(cfg, "youtube")
        acct = {"id": aid, "platform": "youtube", "name": (name or aid)[:80], "handle": handle, "remote_id": remote_id,
                "secret": f"youtube:{aid}", "enabled": enabled, "mode": mode if mode in MODES else "manual",
                "limits": d["limits"], "criteria": d["criteria"], "youtube": d["youtube"], "added": _iso(),
                "scopes": _list(scopes or [SCOPE_UPLOAD]), "auth_at": time.time()}
        if overrides:
            acct = validate_patch(cfg, acct, overrides)
        for i, a in enumerate(data["accounts"]):
            if a["id"] == aid:
                keep = dict(a)
                keep.update({k: acct[k] for k in ("scopes", "auth_at", "secret")})
                if name:
                    keep["name"] = name[:80]
                if handle:
                    keep["handle"] = handle
                if remote_id:
                    keep["remote_id"] = remote_id
                data["accounts"][i] = acct = keep
                break
        else:
            data["accounts"].append(acct)
        if credentials_json is not None and store_secret:
            secrets.set(acct["secret"], credentials_json)
        return acct
    out = _mutate(cfg, work)
    clear_runtime(cfg, out["id"])
    return out


def add_meta_connection(cfg, *, token: str | None, label: str = "Unified login token", token_kind: str = "unknown",
                        expires=None, conn_id: str | None = None) -> dict:
    """Create a Meta connection (token to the secret store) or, with conn_id, replace that connection's token."""
    def work(data):
        existing = {c["id"] for c in data["connections"]}
        if conn_id:
            c = next((x for x in data["connections"] if x["id"] == conn_id), None)
            if not c:
                raise AccountError("no such connection")
            c.update(token_kind=token_kind, expires=expires)
        else:
            n = 1
            while f"meta-{n}" in existing:
                n += 1
            c = {"id": f"meta-{n}", "platform": "meta", "label": label[:80], "secret": f"meta:meta-{n}",
                 "token_kind": token_kind, "expires": expires, "added": _iso()}
            data["connections"].append(c)
        if token is not None:
            secrets.set(c["secret"], token)
        return dict(c)
    return _mutate(cfg, work)


def update_connection(cfg, conn_id: str, patch: dict) -> dict:
    def work(data):
        c = next((x for x in data["connections"] if x["id"] == conn_id), None)
        if not c:
            raise AccountError("no such connection")
        for k in ("token_kind", "expires", "label", "checked_at"):
            if k in patch:
                c[k] = patch[k]
        return dict(c)
    return _mutate(cfg, work)


def add_instagram(cfg, *, connection_id: str, ig_user_id: str, username: str, account_id: str | None = None,
                  mode: str = "manual", overrides: dict | None = None) -> dict:
    ig_user_id = str(ig_user_id)
    if not re.fullmatch(r"\d{5,25}", ig_user_id):
        raise AccountError("bad Instagram user id")

    def work(data):
        conn = next((c for c in data["connections"] if c["id"] == connection_id), None)
        if not conn:
            raise AccountError("no such Meta connection")
        if any(a["platform"] == "instagram" and a.get("remote_id") == ig_user_id for a in data["accounts"]):
            raise AccountError("that Instagram account is already added")
        existing = {a["id"] for a in data["accounts"]}
        aid = account_id or _unique_id(existing, "ig-" + _slug(username or ig_user_id, "account"))
        if not ID_RE.match(aid):
            raise AccountError("bad account id")
        d = _defaults(cfg, "instagram")
        handle = "@" + username.lstrip("@") if username else ""
        acct = {"id": aid, "platform": "instagram", "name": (username or aid).lstrip("@")[:80], "handle": handle,
                "remote_id": ig_user_id, "connection": connection_id, "secret": conn["secret"], "enabled": True,
                "mode": mode if mode in MODES else "manual", "limits": d["limits"], "criteria": d["criteria"],
                "instagram": d["instagram"], "added": _iso()}
        if overrides:
            acct = validate_patch(cfg, acct, overrides)
        data["accounts"].append(acct)
        return acct
    return _mutate(cfg, work)


def update(cfg, account_id: str, patch: dict) -> tuple[dict, list[str]]:
    """Validated patch -> (account, warnings). Raises AccountError."""
    def work(data):
        for i, a in enumerate(data["accounts"]):
            if a["id"] == account_id:
                data["accounts"][i] = new = validate_patch(cfg, a, patch)
                return new
        raise AccountError("no such account")
    new = _mutate(cfg, work)
    return new, warnings_for(new)


def _secret_in_use(data: dict, secret: str, skip_account: str | None = None, skip_conn: str | None = None) -> bool:
    if any(a.get("secret") == secret and a["id"] != skip_account for a in data["accounts"]):
        return True
    return any(c.get("secret") == secret and c["id"] != skip_conn for c in data["connections"])


def remove(cfg, account_id: str) -> bool:
    """Remove an account; its secret goes too when nothing else uses it. A Meta connection stays (it is removed on its own)."""
    def work(data):
        a = next((x for x in data["accounts"] if x["id"] == account_id), None)
        if not a:
            return None
        data["accounts"] = [x for x in data["accounts"] if x["id"] != account_id]
        sec = a.get("secret")
        drop = bool(sec) and a["platform"] == "youtube" and not _secret_in_use(data, sec)
        return sec if drop else ""
    sec = _mutate(cfg, work)
    if sec is None:
        return False
    if sec:
        try:
            secrets.delete(sec)
        except Exception:  # noqa: BLE001
            log.warning("could not delete secret for %s", account_id)
    clear_runtime(cfg, account_id)
    return True


def remove_connection(cfg, conn_id: str, force: bool = False) -> list[str]:
    """Remove a Meta connection and its token. Refuses while accounts use it unless force (which removes them too).
    Returns the removed account ids."""
    def work(data):
        users = [a["id"] for a in data["accounts"] if a.get("connection") == conn_id]
        if users and not force:
            raise AccountError("accounts still use this connection: " + ", ".join(users) + " (remove them first)")
        c = next((x for x in data["connections"] if x["id"] == conn_id), None)
        if not c:
            raise AccountError("no such connection")
        data["accounts"] = [a for a in data["accounts"] if a.get("connection") != conn_id]
        data["connections"] = [x for x in data["connections"] if x["id"] != conn_id]
        return users, c.get("secret")
    users, sec = _mutate(cfg, work)
    if sec:
        try:
            secrets.delete(sec)
        except Exception:  # noqa: BLE001
            log.warning("could not delete secret for %s", conn_id)
    for u in users:
        clear_runtime(cfg, u)
    return users


def public(cfg, acct: dict) -> dict:
    """The account as the page may see it: no secret reference beyond its name, never a value."""
    a = copy.deepcopy(acct)
    a.pop("secret", None)
    a["watermark"] = watermark_of(a)
    return a


# ---------------------------------------------------------------- legacy -> accounts migration
def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _legacy_ig_token(cfg) -> tuple[str | None, dict]:
    """(token, record) from the old store file or the plain token file. Only code sees the token."""
    rec = _read_json(Path(cfg._abs(cfg.instagram.token_store))) or {}
    tok = rec.get("token") if isinstance(rec, dict) else None
    if not tok:
        p = Path(cfg._abs(cfg.instagram.token_file))
        if p.is_file():
            for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                t = ln.strip().strip("\"'")
                if t and not t.startswith("#"):
                    if "=" in t and not t.startswith("IG"):
                        t = t.split("=", 1)[1].strip().strip("\"'")
                    if len(t) >= 20 and not any(ch.isspace() for ch in t):
                        tok = t
                    break
    return tok, (rec if isinstance(rec, dict) else {})


def backfill_legacy_posts(cfg, store) -> dict:
    """Old clip columns -> posts rows (idempotent). YouTube: account of the clip's channel; Instagram: the first
    Instagram account, and only for clips that have no Instagram post row yet."""
    accts = list(cfg)
    yt = {a["id"] for a in accts if a["platform"] == "youtube"}
    ig = [a["id"] for a in accts if a["platform"] == "instagram"]
    n_yt = n_ig = 0
    for c in store.clips_with_post_on("youtube"):
        want = "yt-" + str(c.get("yt_channel") or "main")
        aid = want if want in yt else ("yt-main" if "yt-main" in yt else (sorted(yt)[0] if yt else None))
        if aid and store.backfill_post(c["id"], aid, "youtube", c["video_id"], c.get("url"), c.get("uploaded_wall") or time.time()):
            n_yt += 1
    if ig:
        for c in store.clips_with_post_on("instagram"):
            if not store.clip_platform_has_post(c["id"], "instagram"):
                if store.backfill_post(c["id"], ig[0], "instagram", c["ig_media_id"], c.get("ig_url"),
                                       c.get("ig_posted_wall") or time.time()):
                    n_ig += 1
    return {"youtube": n_yt, "instagram": n_ig}


def _set_if_absent(name: str, value: str) -> bool:
    """Migration copies an old file into the secret store only when the store has nothing under that name yet:
    a newer sign-in (for example a Reconnect) must never be replaced by an older token file. Returns True if written."""
    if secrets.has(name):
        log.info("migration: kept the existing secret %s (the old file was not copied over it)", name)
        return False
    secrets.set(name, value)
    return True


def migrate_if_needed(cfg, store=None) -> dict | None:
    """Once, when accounts.json is missing: build it from config.toml + the old token files, COPY secrets into the
    secret store (the files stay where they are) and backfill the posts table. Returns the migration note or None."""
    if exists(cfg):
        return None
    from .store import Store
    with _FileLock(cfg):
        if exists(cfg):
            return None
        store = store or Store(cfg.db_path)
        yt = cfg.youtube
        data = _empty()
        used: list[str] = []
        chans = _list(getattr(cfg, "yt_channels", []) or [])
        other_langs = sorted({l for c in chans if c["name"] != "main" for l in c.get("langs", [])})
        d = _defaults(cfg, "youtube")
        explicit = {str(c.get("name")) for c in (getattr(yt, "channels", []) or []) if isinstance(c, dict)}
        for ch in chans:
            if ch["name"] not in explicit and not Path(ch["token"]).is_file():
                continue   # the implicit default channel with no old sign-in: a fresh install starts with no accounts
            aid = "yt-" + _slug(ch["name"], "channel") if ch["name"] != "main" else "yt-main"
            acct = {"id": aid, "platform": "youtube", "name": ch.get("title") or ch["name"], "handle": "",
                    "remote_id": "", "secret": f"youtube:{aid}", "enabled": True,
                    "mode": "auto" if yt.autopost else "manual", "limits": copy.deepcopy(d["limits"]),
                    "criteria": copy.deepcopy(d["criteria"]), "youtube": dict(d["youtube"]), "added": _iso(),
                    "scopes": [SCOPE_UPLOAD]}
            if ch.get("langs"):
                acct["criteria"]["langs"] = _list(ch["langs"])
            elif ch["name"] == "main" and other_langs:
                acct["criteria"]["exclude_langs"] = other_langs
            tokp = Path(ch["token"])
            if tokp.is_file():
                try:
                    info = json.loads(tokp.read_text(encoding="utf-8"))
                    _set_if_absent(acct["secret"], json.dumps(info))
                    if isinstance(info, dict) and info.get("scopes"):
                        acct["scopes"] = _list(info["scopes"])
                    acct["auth_at"] = _legacy_auth_at(cfg, ch["name"], tokp)
                    used.append(str(tokp))
                except (OSError, ValueError):
                    log.warning("could not read the token file for %s", aid)
            data["accounts"].append(acct)
        csp = Path(cfg.youtube.client_secret)
        if csp.is_file():
            try:
                json.loads(csp.read_text(encoding="utf-8"))
                _set_if_absent("google:client_secret", csp.read_text(encoding="utf-8"))
                used.append(str(csp))
            except (OSError, ValueError):
                log.warning("client_secret file unreadable; not copied")
        tok, rec = _legacy_ig_token(cfg)
        if tok:
            kind = rec.get("token_kind") or ("system_user" if float(rec.get("expires_at") or 0) > time.time() + 3000 * 86400 else "unknown")
            exp = None if (kind == "system_user" or rec.get("expires_estimated")) else (rec.get("expires_at") or None)
            data["connections"].append({"id": "meta-1", "platform": "meta", "label": "Unified login token",
                                        "secret": "meta:meta-1", "token_kind": kind, "expires": exp, "added": _iso()})
            _set_if_absent("meta:meta-1", tok)
            for p in (Path(cfg._abs(cfg.instagram.token_store)), Path(cfg._abs(cfg.instagram.token_file))):
                if p.is_file():
                    used.append(str(p))
            tf = Path(cfg._abs(cfg.instagram.token_file))
            if tf.is_file():
                try:
                    secure_chmod(tf, 0o600)
                except OSError:
                    pass
            if rec.get("user_id") and rec.get("username"):
                g = _defaults(cfg, "instagram")
                uname = str(rec["username"]).lstrip("@")
                data["accounts"].append({
                    "id": "ig-" + _slug(uname, "account"), "platform": "instagram", "name": uname,
                    "handle": "@" + uname, "remote_id": str(rec["user_id"]), "connection": "meta-1",
                    "secret": "meta:meta-1", "enabled": bool(getattr(cfg.instagram, "enabled", True)),
                    "mode": "auto" if cfg.instagram.autopost else "manual", "limits": g["limits"],
                    "criteria": g["criteria"], "instagram": g["instagram"], "added": _iso()})
        data["migration"] = {"at": _iso(), "from_files": sorted(set(used)),
                             "files_safe_to_delete_after_check": sorted(set(used))}
        # the registry is written last: a crash before this line simply re-runs the (idempotent) migration
        save(cfg, data)
    counts = backfill_legacy_posts(cfg, store)
    def note(dd):
        dd["migration"]["posts_backfilled"] = counts
    _mutate(cfg, note)
    log.info("accounts migrated: %d accounts, %d connections, posts backfilled %s",
             len(data["accounts"]), len(data["connections"]), counts)
    return load(cfg).get("migration")


def _legacy_auth_at(cfg, channel: str, tokp: Path) -> float | None:
    if channel == "main":
        try:
            return float(json.loads((Path(cfg.data_dir) / "youtube_auth.json").read_text(encoding="utf-8"))["authorized_at"])
        except (OSError, ValueError, KeyError):
            pass
    try:
        st = tokp.stat()
        return float(getattr(st, "st_birthtime", st.st_mtime))
    except OSError:
        return None
