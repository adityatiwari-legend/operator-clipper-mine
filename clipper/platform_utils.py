"""Everything that differs between macOS, Windows and Linux, in one place.

All checks look at sys.platform / os.name at call time (not import time) so tests can monkeypatch them.

  low_priority_cmd(cmd)      prefix `nice -n 10` on POSIX (Windows uses a priority class instead, see popen_kwargs)
  popen_kwargs(...)          extra subprocess kwargs: no console window + below-normal priority on Windows
  video_encoder_args(...)    ffmpeg video encoder arguments for the configured clip.encoder
  run_encode(...)            run an ffmpeg render with the hardware encoder, retry with libx264 if it fails
  keep_awake()               context manager that stops the machine sleeping while the watcher runs
  file locks                 lock_fd / unlock_fd / file_lock (fcntl on POSIX, msvcrt on Windows)
  secure_chmod(...)          chmod that is a no-op on Windows
  pid_alive(pid)             liveness check that never kills the process (os.kill(pid, 0) would on Windows)
  ffmpeg_filter_path(path)   escape a file path for use inside an ffmpeg filter string
"""
from __future__ import annotations

import contextlib
import functools
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("clipper.platform")

# Windows process-creation flags (the subprocess constants only exist on Windows)
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200


def is_windows() -> bool:
    return sys.platform.startswith("win")   # same answer as os.name == "nt" in practice, and one switch for tests


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


# ------------------------------------------------------------------------------------------- subprocess helpers
def low_priority_cmd(cmd: list) -> list:
    """Run `cmd` at low CPU priority. POSIX: prepend `nice -n 10` when nice exists. Windows: unchanged (the
    BELOW_NORMAL priority class from popen_kwargs() does the same job)."""
    cmd = list(cmd)
    if is_windows():
        return cmd
    nice = shutil.which("nice")
    return [nice, "-n", "10"] + cmd if nice else cmd


def popen_kwargs(low: bool = True, new_group: bool = False) -> dict:
    """Extra kwargs for subprocess.run / Popen. Windows: hide the console window, optionally below-normal priority
    (low) and a new process group (new_group: Ctrl+C in the terminal then does not reach the child). POSIX: {}
    (new_group maps to start_new_session=True there)."""
    if is_windows():
        flags = CREATE_NO_WINDOW
        if low:
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", BELOW_NORMAL_PRIORITY_CLASS)
        if new_group:
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", CREATE_NEW_PROCESS_GROUP)
        return {"creationflags": flags}
    if new_group:
        return {"start_new_session": True}
    return {}


def pid_alive(pid) -> bool:
    """True when a process with this pid exists. Never signals it (on Windows os.kill(pid, 0) would terminate it)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if is_windows():
        try:
            import ctypes
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return k32.GetLastError() == 5        # ERROR_ACCESS_DENIED: exists, not ours
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def install_signal_handlers(handler) -> list:
    """Register `handler(signum, frame)` for Ctrl+C and, where it exists, SIGTERM (and SIGBREAK on Windows, which is
    what Ctrl+Break and closing the console deliver). Never raises (signal only works on the main thread). Returns the
    signals that were registered."""
    import signal
    names = ["SIGINT", "SIGTERM"] + (["SIGBREAK"] if is_windows() else [])
    done = []
    for n in names:
        sig = getattr(signal, n, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
            done.append(n)
        except (ValueError, OSError, RuntimeError):
            pass
    return done


# ------------------------------------------------------------------------------------------- video encoder
# explicit config value -> ffmpeg codec name; "libx264" means software
_ENCODER_NAMES = {"videotoolbox": "h264_videotoolbox", "nvenc": "h264_nvenc", "qsv": "h264_qsv", "amf": "h264_amf",
                  "h264_videotoolbox": "h264_videotoolbox", "h264_nvenc": "h264_nvenc", "h264_qsv": "h264_qsv",
                  "h264_amf": "h264_amf"}
_SOFTWARE = ("libx264", "x264", "software", "cpu", "none", "off")
AUTO_ORDER = ("h264_nvenc", "h264_qsv", "h264_amf")     # Windows / Linux preference for "auto"

_enc_lock = threading.Lock()
_probe_cache: dict[str, str | None] = {}      # ffmpeg path -> chosen hardware codec (or None)
_hw_failures: dict[str, int] = {}             # codec -> renders that failed with it but worked with libx264
_HW_DISABLE_AFTER = 2


def _ffmpeg_bin() -> str:
    from .config import find_bin
    return find_bin("ffmpeg") or "ffmpeg"


def list_encoders(ffmpeg: str | None = None) -> str:
    """Output of `ffmpeg -hide_banner -encoders` ("" when ffmpeg cannot be run)."""
    try:
        r = subprocess.run([ffmpeg or _ffmpeg_bin(), "-hide_banner", "-encoders"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=20, **popen_kwargs(low=False))
        return r.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _has_encoder(listing: str, name: str) -> bool:
    for ln in listing.splitlines():
        parts = ln.split()
        if len(parts) >= 2 and parts[1] == name and parts[0].startswith("V"):
            return True
    return False


def probe_encoder(codec: str, ffmpeg: str | None = None) -> bool:
    """A 2-frame test encode: an encoder can be compiled in without a GPU or driver behind it."""
    try:
        r = subprocess.run([ffmpeg or _ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=256x256:r=10", "-frames:v", "3", "-pix_fmt", "yuv420p", "-c:v", codec,
                            "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25, **popen_kwargs(low=False))
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pick_auto_encoder(listing: str, platform: str | None = None, test=None) -> str | None:
    """The hardware H.264 codec "auto" would use, or None for libx264. macOS: VideoToolbox (always present there).
    Elsewhere: the first of nvenc, qsv, amf that is in `listing` (and passes `test(codec)` when given)."""
    plat = platform if platform is not None else sys.platform
    if plat == "darwin":
        return "h264_videotoolbox"
    for codec in AUTO_ORDER:
        if _has_encoder(listing, codec) and (test is None or test(codec)):
            return codec
    return None


def hw_codec(cfg) -> str | None:
    """The hardware codec to try first for this config ("clip.encoder"), or None for software. Probing for "auto"
    off macOS runs once per ffmpeg binary and is cached."""
    want = str(getattr(getattr(cfg, "clip", None), "encoder", "auto") or "auto").strip().lower()
    if want in _SOFTWARE:
        return None
    codec = _ENCODER_NAMES.get(want)
    if codec is None:       # "auto" and anything unknown
        if is_macos():
            codec = "h264_videotoolbox"
        else:
            ff = _ffmpeg_bin()
            with _enc_lock:
                if ff not in _probe_cache:
                    codec = pick_auto_encoder(list_encoders(ff), "linux", test=lambda c: probe_encoder(c, ff))
                    _probe_cache[ff] = codec
                    log.info("encoder auto: %s", codec or "libx264 (no working hardware encoder found)")
                codec = _probe_cache[ff]
    with _enc_lock:
        if codec and _hw_failures.get(codec, 0) >= _HW_DISABLE_AFTER:
            return None
    return codec


def use_hw(cfg) -> bool:
    return hw_codec(cfg) is not None


def hwaccel_input_args(cfg, hw: bool = True) -> list:
    """Hardware decode flags placed before -i. Only VideoToolbox on macOS has them (other platforms decode in
    software, which is the safe choice with this filter graph)."""
    if hw and is_macos() and hw_codec(cfg) == "h264_videotoolbox":
        return ["-hwaccel", "videotoolbox"]
    return []


def video_encoder_args(cfg, hw: bool) -> list:
    """ffmpeg arguments that select the video encoder. hw=False (or no hardware encoder) -> libx264."""
    codec = hw_codec(cfg) if hw else None
    br = str(getattr(cfg.clip, "video_bitrate", "8M"))
    rate = ["-b:v", br, "-maxrate", "12M", "-bufsize", "16M"]
    if codec == "h264_videotoolbox":     # Apple media engine: ~4x less CPU than libx264
        return ["-c:v", codec, *rate, "-profile:v", "high"]
    if codec == "h264_nvenc":
        return ["-c:v", codec, "-rc", "vbr", "-cq", "23", *rate, "-profile:v", "high", "-pix_fmt", "yuv420p"]
    if codec == "h264_qsv":
        return ["-c:v", codec, *rate, "-profile:v", "high", "-pix_fmt", "nv12"]
    if codec == "h264_amf":
        return ["-c:v", codec, "-quality", "balanced", *rate, "-profile:v", "high", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]


def run_encode(cfg, build, what: str = "render", **run_kw) -> subprocess.CompletedProcess:
    """Run an ffmpeg render. `build(use_hw: bool) -> cmd list`. Tries the hardware encoder first; if that render
    fails it is retried with libx264. A hardware encoder that keeps failing while libx264 works is switched off for
    the rest of the session (no wasted first attempt on every clip). Low priority and no console window are applied
    here; callers should NOT wrap the command in low_priority_cmd themselves."""
    kw = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", **popen_kwargs(), **run_kw}

    def go(flag: bool):
        return subprocess.run(low_priority_cmd(build(flag)), **kw)

    codec = hw_codec(cfg)
    r = go(codec is not None)
    if r.returncode != 0 and codec is not None:
        log.warning("hardware %s failed (%s), retrying with libx264: %s", what, codec, (r.stderr or "")[-200:])
        r = go(False)
        if r.returncode == 0:
            with _enc_lock:
                _hw_failures[codec] = _hw_failures.get(codec, 0) + 1
                if _hw_failures[codec] == _HW_DISABLE_AFTER:
                    log.warning("%s keeps failing here: using libx264 from now on", codec)
    return r


def reset_encoder_cache() -> None:
    """Forget the probed encoder and failure counts (tests, or after changing the GPU driver)."""
    with _enc_lock:
        _probe_cache.clear()
        _hw_failures.clear()


# ------------------------------------------------------------------------------------------- keep awake
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


@contextlib.contextmanager
def keep_awake():
    """Stop the machine sleeping while the block runs. macOS: `caffeinate -dimsu -w <pid>`. Windows:
    SetThreadExecutionState (per thread: enter and leave from the same thread). Linux: nothing."""
    proc = None
    set_state = None
    try:
        if is_macos():
            exe = shutil.which("caffeinate")
            if exe:
                proc = subprocess.Popen([exe, "-dimsu", "-w", str(os.getpid())], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        elif is_windows():
            try:
                import ctypes
                set_state = ctypes.windll.kernel32.SetThreadExecutionState  # type: ignore[attr-defined]
                set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)
            except Exception as e:  # noqa: BLE001
                log.warning("could not set keep-awake: %s", e)
                set_state = None
    except Exception as e:  # noqa: BLE001
        log.warning("could not keep the machine awake: %s", e)
    try:
        yield
    finally:
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.terminate()
        if set_state is not None:
            with contextlib.suppress(Exception):
                set_state(ES_CONTINUOUS)


# ------------------------------------------------------------------------------------------- file locks
class LockBusy(BlockingIOError):
    """Non-blocking lock attempt found the lock held."""


def lock_fd(fd, exclusive: bool = True, blocking: bool = True) -> None:
    """Lock a file (an int fd or an object with fileno()). POSIX: flock (shared or exclusive). Windows: msvcrt.locking
    on byte 0, which has no shared mode, so a shared request is exclusive there (readers just queue). blocking=False
    raises LockBusy (a BlockingIOError) instead of waiting."""
    n = fd if isinstance(fd, int) else fd.fileno()
    if is_windows():
        import msvcrt
        os.lseek(n, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(n, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not blocking:
                    raise LockBusy("lock is held") from None
                time.sleep(0.05)
    import fcntl
    op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not blocking:
        op |= fcntl.LOCK_NB
    try:
        fcntl.flock(n, op)
    except BlockingIOError:
        raise LockBusy("lock is held") from None


def unlock_fd(fd) -> None:
    n = fd if isinstance(fd, int) else fd.fileno()
    if is_windows():
        import msvcrt
        os.lseek(n, 0, os.SEEK_SET)
        msvcrt.locking(n, msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    fcntl.flock(n, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path, exclusive: bool = True, blocking: bool = True):
    """Hold a lock on `path` (created if missing) for the block, on a fresh descriptor, so it serialises threads and
    processes alike. Yields nothing. Raises LockBusy when blocking=False and the lock is held."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        lock_fd(fd, exclusive, blocking)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                unlock_fd(fd)
    finally:
        os.close(fd)


def secure_chmod(path, mode: int) -> None:
    """chmod on POSIX; silently nothing on Windows (permissions there come from the user profile's ACLs)."""
    if is_windows():
        return
    try:
        os.chmod(path, mode)
    except OSError as e:
        log.debug("chmod %s failed: %s", path, e)


def replace_file(src, dst, tries: int = 40) -> None:
    """os.replace that rides out Windows sharing violations (another process briefly has `dst` open for reading)."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not is_windows() or i == tries - 1:
                raise
            time.sleep(0.05)


# ------------------------------------------------------------------------------------------- ffmpeg paths
def ffmpeg_filter_path(path) -> str:
    """A file path embedded in an ffmpeg filter option (subtitles=, movie=, drawtext fontfile=): forward slashes,
    escape the drive-letter colon, quotes and the filtergraph separators. Wrap the result in single quotes."""
    s = str(path).replace("\\", "/")
    for ch in ("\\", ":", "'", ",", ";", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s
