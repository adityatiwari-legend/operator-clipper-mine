"""Progress reporting: desktop notifications (macOS, Windows, Linux), run counters, AI health, status.json, hourly summary, login age."""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .platform_utils import popen_kwargs, replace_file

log = logging.getLogger("clipper.notify")
_lock = threading.Lock()
_last_sent: dict[str, float] = {}

# counters for this run and for the current hour
STATS = {"moments": 0, "ready": 0, "bangers": 0, "review": 0, "skipped": 0, "rejected": 0, "uploaded": 0, "upload_failed": 0,
         "ai_fail": 0}
HOUR = dict.fromkeys(STATS, 0)
PER_STREAM: dict[str, dict] = {}
AI = {"ok": True, "consecutive_fail": 0, "last_error": "", "down_since": None}


# Instagram events. ig_failed / ig_login are always on (like failures). ig_uploaded follows "uploaded".
IG_ALIAS = {"ig_uploaded": "uploaded", "ig_failed": "upload_failed", "ig_login": "login"}
IG_ALWAYS = {"ig_failed", "ig_login"}


def _ncfg(cfg):
    return getattr(cfg, "notify", None)


def count(key: str, stream: str | None = None, n: int = 1):
    with _lock:
        STATS[key] = STATS.get(key, 0) + n
        HOUR[key] = HOUR.get(key, 0) + n
        if stream:
            d = PER_STREAM.setdefault(stream, dict.fromkeys(STATS, 0))
            d[key] = d.get(key, 0) + n


def _esc(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


_PS_TOAST = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$esc = { param($s) [System.Security.SecurityElement]::Escape([string]$s) }
$audio = if ($env:CLIPPER_TOAST_SOUND -eq '1') { '' } else { '<audio silent="true"/>' }
$xml = '<toast><visual><binding template="ToastGeneric"><text>' + (& $esc $env:CLIPPER_TOAST_TITLE) + '</text><text>' +
       (& $esc $env:CLIPPER_TOAST_BODY) + '</text></binding></visual>' + $audio + '</toast>'
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""


def build_notification(platform: str, title: str, message: str, subtitle: str = "", sound: str = ""):
    """(argv, extra_env) that shows one desktop notification on `platform` (a sys.platform value), or None when the
    platform has no notifier we can use. macOS: osascript. Windows: a PowerShell toast through the built-in
    Windows.UI.Notifications API (no module to install). Linux: notify-send."""
    if platform == "darwin":
        script = f'display notification "{_esc(message)[:220]}" with title "{_esc(title)[:80]}"'
        if subtitle:
            script += f' subtitle "{_esc(subtitle)[:80]}"'
        if sound:
            script += f' sound name "{_esc(sound)}"'
        return ["osascript", "-e", script], {}
    if platform.startswith("win"):
        head = f"{title[:80]} - {subtitle[:80]}" if subtitle else title[:80]
        env = {"CLIPPER_TOAST_TITLE": head, "CLIPPER_TOAST_BODY": message[:220], "CLIPPER_TOAST_SOUND": "1" if sound else "0"}
        exe = shutil.which("powershell") or "powershell.exe"   # not pwsh 7: no WinRT projection
        return [exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
                "-Command", _PS_TOAST], env
    exe = shutil.which("notify-send")
    if exe:
        return [exe, "-a", "Operator Clipper", title[:80], (f"{subtitle[:80]}\n" if subtitle else "") + message[:220]], {}
    return None


def _show(argv, env):
    try:
        e = {**os.environ, **env} if env else None
        subprocess.run(argv, capture_output=True, timeout=10, env=e, stdin=subprocess.DEVNULL, **popen_kwargs(low=False))
    except Exception as ex:  # noqa: BLE001  (never raise from a notification)
        log.debug("notification failed: %s", ex)


def send(cfg, event: str, title: str, message: str, subtitle: str = "", dedupe_s: float = 0.0):
    """Log the event and, if enabled for it, show a desktop notification (macOS / Windows / Linux, whichever applies;
    otherwise the log line is all there is). Never raises and never blocks the caller."""
    log.info("NOTIFY %s: %s | %s %s", event, title, subtitle, message)
    n = _ncfg(cfg)
    if not n or not n.enabled:
        return
    events = set(n.events)
    if event not in events and IG_ALIAS.get(event) not in events and event not in IG_ALWAYS:
        return
    key = f"{event}:{title}:{message}"
    now = time.time()
    with _lock:
        if dedupe_s and now - _last_sent.get(key, 0) < dedupe_s:
            return
        _last_sent[key] = now
    loud = bool(n.sound and (event in set(n.sound_events) or IG_ALIAS.get(event) in set(n.sound_events)
                             or event in IG_ALWAYS))
    try:
        built = build_notification(sys.platform, title, message, subtitle, n.sound if loud else "")
    except Exception as e:  # noqa: BLE001
        log.debug("notification failed: %s", e)
        return
    if built:
        threading.Thread(target=_show, args=built, daemon=True, name="notify").start()


# ---------------------------------------------------------------- AI health
def ai_ok(cfg):
    with _lock:
        was_down = not AI["ok"]
        AI.update(ok=True, consecutive_fail=0, down_since=None)
    if was_down:
        send(cfg, "ai", "Operator Clipper: Claude is back", "AI titles and cuts are working again.")


def ai_failed(cfg, err: str):
    count("ai_fail")
    with _lock:
        AI["consecutive_fail"] += 1
        AI["last_error"] = err[:300]
        fails = AI["consecutive_fail"]
        newly_down = AI["ok"] and fails >= 2
        if newly_down:
            AI.update(ok=False, down_since=time.time())
    if newly_down:
        send(cfg, "ai", "Operator Clipper: Claude unavailable",
             "Clips are still cut but held for your review (no AI title). Possibly the plan usage limit. "
             + err[:120], dedupe_s=1800)


# ---------------------------------------------------------------- YouTube login age
def auth_stamp_path(cfg) -> Path:
    return cfg.data_dir / "youtube_auth.json"


def write_auth_stamp(cfg):
    auth_stamp_path(cfg).write_text(json.dumps({"authorized_at": time.time()}), encoding="utf-8")


def auth_age_days(cfg, account_id: str = "yt-main") -> float | None:
    """Days since the last interactive sign-in (Testing-mode Google apps expire the login after 7 days)."""
    try:
        from . import accounts
        a = accounts.get(cfg, account_id)
        if a and a.get("auth_at"):
            return (time.time() - float(a["auth_at"])) / 86400.0
    except Exception:  # noqa: BLE001
        pass
    if account_id != "yt-main":
        return None
    p = auth_stamp_path(cfg)
    ts = None
    if p.exists():
        try:
            ts = float(json.loads(p.read_text(encoding="utf-8"))["authorized_at"])
        except (OSError, ValueError, KeyError):
            ts = None
    if ts is None:
        tok = Path(cfg.youtube.token)
        if not tok.exists():
            return None
        st = tok.stat()
        ts = getattr(st, "st_birthtime", st.st_mtime)  # creation time survives refresh rewrites on APFS
    return (time.time() - ts) / 86400.0


def check_login(cfg):
    expiry = float(getattr(cfg.youtube, "login_expiry_days", 7))
    if expiry <= 0:
        return
    try:
        from . import accounts
        accts = [a for a in accounts.list(cfg, "youtube") if a.get("enabled", True)]
    except Exception:  # noqa: BLE001
        accts = []
    for a in accts or [{"id": "yt-main", "name": "YouTube"}]:
        days = auth_age_days(cfg, a["id"])
        if days is None:
            continue
        left = expiry - days
        if left <= 1.0:
            send(cfg, "login", f"Operator Clipper: {a.get('name') or 'YouTube'} login expiring",
                 f"About {max(0.0, left) * 24:.0f} h left. Reconnect it on the Accounts page "
                 "(or run: .venv/bin/python -m clipper auth)", dedupe_s=6 * 3600)


# ---------------------------------------------------------------- status file + hourly summary
def disk_usage_gb(path: Path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / 1e9


class Reporter(threading.Thread):
    """Writes data/status.json every 15 s, logs + notifies an hourly summary, checks login age."""

    def __init__(self, cfg, store, recorders, cutter, sources, stop, uploader_ref):
        super().__init__(daemon=True, name="reporter")
        self.cfg, self.store, self.recorders, self.cutter = cfg, store, recorders, cutter
        self.sources, self.stop_evt, self.uploader_ref = sources, stop, uploader_ref
        self.started = time.time()
        self._disk, self._disk_at = 0.0, 0.0
        self._live_before: set[str] = set()

    def snapshot(self) -> dict:
        now = time.time()
        live, watched = [], []
        for s in list(self.sources):
            rec = self.recorders.get(s.key)
            sess = rec.current_session() if rec else None
            info = rec.info if rec else None
            watched.append({"key": s.key, "url": s.url, "platform": s.platform, "lang": s.lang, "star": bool(s.star),
                            "name": (info.display_name if info else "") or s.name_hint or s.handle,
                            "live": bool(sess), "title": (info.title if info and sess else ""),
                            "game": (info.game if info and sess else "")})
            if sess:
                info = rec.info
                live.append({"key": s.key, "name": (info.display_name if info else "") or s.name_hint or s.handle,
                             "game": info.game if info else "", "title": info.title if info else "",
                             "since": sess.start_wall, "lang": s.lang})
        if now - self._disk_at > 60:
            self._disk, self._disk_at = disk_usage_gb(self.cfg.sessions_dir), now
        up = self.uploader_ref()
        with _lock:
            stats, per, ai = dict(STATS), {k: dict(v) for k, v in PER_STREAM.items()}, dict(AI)
        return {"updated": now, "started": self.started, "pid": os.getpid(), "autopost": bool(getattr(up, "autopost", self.cfg.youtube.autopost) if up else self.cfg.youtube.autopost),
                "streams_total": len(watched), "streams": watched, "live": live, "stats": stats, "per_stream": per, "ai": ai,
                "queue": self.cutter.q.qsize(), "busy_workers": getattr(self.cutter, "busy", 0),
                "workers": int(getattr(self.cfg.clip, "workers", 3)),
                "next_upload_at": getattr(up, "next_allowed", None) if up else None,
                "disk_gb": round(self._disk, 1), "login_age_days": auth_age_days(self.cfg)}

    def run(self):
        path = self.cfg.data_dir / "status.json"
        last_hour = time.time()
        last_login_check = 0.0
        while not self.stop_evt.wait(15):
            try:
                snap = self.snapshot()
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(snap, indent=1, default=str))
                replace_file(tmp, path)
                live_now = {x["key"] for x in snap["live"]}
                for x in snap["live"]:
                    if x["key"] not in self._live_before:
                        send(self.cfg, "live", f"{x['name']} is live", x["title"][:120] or x["game"], dedupe_s=600)
                self._live_before = live_now
                if time.time() - last_login_check > 3600:
                    last_login_check = time.time()
                    check_login(self.cfg)
                if time.time() - last_hour >= 3600:
                    last_hour = time.time()
                    self.hourly(snap)
            except Exception:
                log.exception("reporter error")
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def hourly(self, snap: dict):
        with _lock:
            h = dict(HOUR)
            for k in HOUR:
                HOUR[k] = 0
        msg = (f"{h['moments']} moments, {h['ready']} clips ready ({h['bangers']} 🔥), {h['review']} need review, "
               f"{h['skipped'] + h['rejected']} skipped, {h['uploaded']} posted")
        live = ", ".join(x["name"] for x in snap["live"][:6]) + ("…" if len(snap["live"]) > 6 else "")
        log.info("HOURLY SUMMARY: %s | live %d/%d: %s | queue %d | disk %.1f GB | AI %s",
                 msg, len(snap["live"]), snap["streams_total"], live, snap["queue"], snap["disk_gb"],
                 "ok" if snap["ai"]["ok"] else "DOWN")
        send(self.cfg, "hourly", "Operator Clipper: last hour", msg, subtitle=f"{len(snap['live'])} streamers live")
