"""YouTube Shorts upload: credentials from the secret store, per-account upload, pacing helpers, dry-run.
The per-account posting threads live in posting.py."""
from __future__ import annotations

import json
import logging
import random
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
SCOPES_SIGNIN = SCOPES + ["https://www.googleapis.com/auth/youtube.readonly"]   # + read the channel name
log = logging.getLogger("clipper.youtube")
from . import secrets


class QuotaExceeded(Exception):
    pass


class SetupNeeded(Exception):
    pass


SETUP_STEPS = """
YouTube is not connected yet: no Google sign-in file (client_secret.json) was found.

Create it once (about 10 minutes):
  1. https://console.cloud.google.com/  ->  create a project (any name)
  2. APIs & Services -> Library -> enable "YouTube Data API v3"
  3. OAuth consent screen (Google Auth Platform): External, app name + your email,
     add yourself under Audience -> Test users, then click "Publish app"
     (otherwise the login expires after 7 days)
  4. Clients (Credentials) -> Create client -> Application type "Desktop app" -> Create
     -> Download JSON
  5. Run this again. The downloaded client_secret_....json in ~/Downloads is picked up
     automatically (or save it as {target}).
"""


def _adopt_downloaded_secret(target: Path) -> Path:
    """Find a Google-downloaded client_secret_*.json and copy it into place."""
    import shutil
    candidates = []
    for d in (target.parent, Path.home() / "Downloads", Path.home() / "Desktop"):
        candidates += d.glob("client_secret*.json")
    for c in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(c.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if "installed" in data:
            shutil.copyfile(c, target)
            print(f"Using Google client file {c} -> {target}")
            return target
        if "web" in data:
            print(f"Skipping {c}: it is a 'Web application' client. Create a 'Desktop app' client instead.")
    raise SetupNeeded(SETUP_STEPS.format(target=target))


def channel_names(cfg) -> list[str]:
    return [c["name"] for c in getattr(cfg, "yt_channels", [])] or ["main"]


def channel_info(cfg, name: str | None) -> dict:
    for c in getattr(cfg, "yt_channels", []):
        if c["name"] == (name or "main"):
            return c
    raise ValueError(f"unknown YouTube channel {name!r}; configured: {channel_names(cfg)}")


def clip_channel(clip: dict) -> str:
    """The channel a clip is meant for: yt_channel saved by the cutter (ai_json), else main."""
    try:
        d = json.loads(clip.get("ai_json") or "{}") or {}
    except ValueError:
        d = {}
    return str(clip.get("yt_channel") or d.get("yt_channel") or "main")


def credentials_for(cfg, acct: dict):
    """google-auth Credentials for an account from its secret (refreshed and written back when expired).
    Raises SetupNeeded when there is no sign-in or Google revoked it."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    raw = secrets.get(acct.get("secret") or "")
    if not raw:
        raise SetupNeeded(f"{acct.get('name') or acct['id']} is not connected to Google yet. Connect it on the Accounts page.")
    try:
        creds = Credentials.from_authorized_user_info(json.loads(raw), None)
    except (ValueError, KeyError):
        raise SetupNeeded(f"The saved Google sign-in for {acct.get('name') or acct['id']} is unreadable. Reconnect it.") from None
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise SetupNeeded(f"Google rejected the saved sign-in for {acct.get('name') or acct['id']} "
                              f"(revoked or expired). Reconnect it. ({secrets.scrub(e)[:120]})") from None
        secrets.set(acct["secret"], creds.to_json())
        return creds
    raise SetupNeeded(f"{acct.get('name') or acct['id']} needs to be reconnected to Google.")


def legacy_account(cfg, channel: str | None):
    """Account for an old channel name ("main", "india"): id yt-<name>."""
    from . import accounts
    name = channel or "main"
    for a in accounts.list(cfg, "youtube"):
        if a["id"] in (name, "yt-" + name):
            return a
    return None


def get_credentials(cfg, interactive: bool = False, channel: str | None = None):
    """Compatibility: credentials for the account of an old channel name. interactive=True runs the browser
    sign-in once (CLI `auth`) and stores the result in the secret store + accounts.json."""
    from . import accounts
    ch = channel_info(cfg, channel)
    acct = legacy_account(cfg, ch["name"])
    if acct and secrets.has(acct["secret"]):
        try:
            return credentials_for(cfg, acct)
        except SetupNeeded:
            if not interactive:
                raise
    if not interactive:
        flag = f" --channel {ch['name']}" if ch["name"] != "main" else ""
        raise RuntimeError(f"YouTube channel {ch['name']!r} not authorised: run `python -m clipper auth{flag}` "
                           "or connect it on the Accounts page")
    from google_auth_oauthlib.flow import InstalledAppFlow
    raw = secrets.get("google:client_secret")
    if not raw:
        secret = Path(cfg.youtube.client_secret)
        if not secret.exists():
            secret = _adopt_downloaded_secret(secret)
        raw = secret.read_text(encoding="utf-8")
        secrets.set("google:client_secret", raw)
    flow = InstalledAppFlow.from_client_config(json.loads(raw), scopes=SCOPES_SIGNIN)
    creds = flow.run_local_server(port=0)
    title, remote_id, handle = ch["title"], "", ""
    try:
        from googleapiclient.discovery import build
        items = build("youtube", "v3", credentials=creds, cache_discovery=False).channels().list(
            part="snippet", mine=True).execute().get("items") or []
        if items:
            sn = items[0].get("snippet") or {}
            title, remote_id, handle = sn.get("title") or title, items[0].get("id", ""), sn.get("customUrl", "")
    except Exception:  # noqa: BLE001  (name lookup is a bonus)
        pass
    aid = acct["id"] if acct else ("yt-main" if ch["name"] == "main" else "yt-" + ch["name"])
    accounts.add_youtube(cfg, name=title, remote_id=remote_id, handle=handle, credentials_json=creds.to_json(),
                         scopes=list(creds.scopes or SCOPES_SIGNIN), account_id=aid)
    return creds


def _clean_desc(desc) -> str:
    from .ai import strip_promo
    return strip_promo(desc)


def build_body(cfg, clip: dict, acct: dict | None = None) -> dict:
    yt = cfg.youtube
    ay = (acct or {}).get("youtube") or {}
    try:
        tags = json.loads(clip.get("tags_json") or "null")
    except ValueError:
        tags = None
    tags = list(tags) if tags else list(yt.tags)
    lang = ay.get("default_language") or getattr(yt, "default_language", "en")
    return {"snippet": {"title": clip["title"][:100], "description": _clean_desc(clip.get("description")), "tags": tags,
                        "categoryId": str(ay.get("category_id") or yt.category_id), "defaultLanguage": lang,
                        "defaultAudioLanguage": lang},
            "status": {"privacyStatus": ay.get("privacy") or yt.privacy, "selfDeclaredMadeForKids": False}}


# ---------------------------------------------------------------- pacing (look human, not like a bot)
def clip_source(clip: dict) -> str:
    try:
        return (json.loads(clip.get("ai_json") or "{}") or {}).get("source", "")
    except ValueError:
        return ""


def daily_cap(store, yt, now: float | None = None, channel: str | None = None) -> int:
    """max_uploads_per_day, ramped for a new channel: ramp_caps[week] counted from ramp_start
    (YYYY-MM-DD) or, if empty, from the first upload in the queue."""
    now = now or time.time()
    cap = int(yt.max_uploads_per_day)
    caps = list(getattr(yt, "ramp_caps", []) or [])
    if not caps:
        return cap
    start = None
    rs = str(getattr(yt, "ramp_start", "") or "").strip()
    if rs:
        try:
            start = datetime.fromisoformat(rs).timestamp()
        except ValueError:
            start = None
    if start is None:
        start = store.first_upload_wall(channel)
    if start is None:
        return min(cap, int(caps[0]))
    week = max(0, int((now - start) // (7 * 86400)))
    return min(cap, int(caps[min(week, len(caps) - 1)]))


def quiet_until(yt, now: float | None = None) -> float | None:
    """If now is inside quiet_hours ("HH:MM-HH:MM" in quiet_tz), return when they end, else None."""
    qh = str(getattr(yt, "quiet_hours", "") or "").strip()
    if not qh:
        return None
    try:
        a, b = [x.strip() for x in qh.split("-")]
        tz = ZoneInfo(getattr(yt, "quiet_tz", "America/New_York"))
        dt = datetime.fromtimestamp(now or time.time(), tz)
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
    except Exception:
        return None
    start = dt.replace(hour=ah, minute=am, second=0, microsecond=0)
    end = dt.replace(hour=bh, minute=bm, second=0, microsecond=0)
    if start <= end:
        inside = start <= dt < end
    else:  # wraps midnight
        inside = dt >= start or dt < end
        if dt >= start:
            end = end + timedelta(days=1)
    return end.timestamp() if inside else None


def quiet_minutes(yt) -> float:
    qh = str(getattr(yt, "quiet_hours", "") or "").strip()
    try:
        a, b = [x.strip() for x in qh.split("-")]
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
    except Exception:
        return 0.0
    return float(((bh * 60 + bm) - (ah * 60 + am)) % 1440)


def next_gap_seconds(yt, cap: int | None = None) -> float:
    """Random gap that spreads `cap` uploads over the posting hours of a day (24 h minus quiet hours),
    so posts never come in a burst: average gap = posting minutes / cap, randomised +-40%,
    clamped to [min_minutes_between_posts, max_minutes_between_posts]."""
    lo = float(yt.min_minutes_between_posts)
    hi = max(lo, float(getattr(yt, "max_minutes_between_posts", lo)))
    if cap:
        avg = (1440.0 - quiet_minutes(yt)) / max(1, int(cap))
        g = avg * random.uniform(0.6, 1.4)
    else:
        g = random.uniform(lo, hi)
    return min(hi, max(lo, g)) * 60.0


# ---------------------------------------------------------------- ranking
def clip_flags(clip: dict) -> dict:
    try:
        d = json.loads(clip.get("ai_json") or "{}") or {}
    except ValueError:
        d = {}
    return {"banger": bool(d.get("banger")), "star": bool(d.get("star")), "source": d.get("source", ""),
            "sensitive": bool(d.get("sensitive")), "sensitive_reason": str(d.get("sensitive_reason", "")),
            "yt_channel": str(clip.get("yt_channel") or d.get("yt_channel") or "main")}


def priority(clip: dict, yt, now: float) -> float:
    """score * 0.5 ** (age_hours / half_life), x banger_boost for bangers and x star_boost for top streamers."""
    age_h = max(0.0, (now - (clip.get("created_wall") or now)) / 3600.0)
    f = clip_flags(clip)
    boost = (float(getattr(yt, "banger_boost", 1.3)) if f["banger"] else 1.0) * \
            (float(getattr(yt, "star_boost", 1.2)) if f["star"] else 1.0)
    return float(clip.get("score") or 0.0) * boost * 0.5 ** (age_h / float(yt.freshness_half_life_hours))


def rank_pending(store, yt, now: float | None = None, autopost_filter: bool = True) -> list[tuple[dict, float, str]]:
    """Pending clips as [(clip, priority, skip_reason)] sorted by priority. skip_reason == "" means eligible.
    Eligibility: score >= min_score_autopost, age <= max_age_hours, streamer under per_streamer_daily_cap (24 h)."""
    now = now or time.time()
    per = store.uploads_by_stream_since(now - 86400)
    out = []
    for c in store.list("pending"):
        pr = priority(c, yt, now)
        reason = ""
        if autopost_filter:
            age_h = (now - (c.get("created_wall") or now)) / 3600.0
            sk = c.get("stream_key") or c["channel"]
            if float(c.get("score") or 0.0) < yt.min_score_autopost:
                reason = f"score {c.get('score')} < min_score_autopost {yt.min_score_autopost}"
            elif age_h > yt.max_age_hours:
                reason = f"age {age_h:.1f}h > max_age_hours {yt.max_age_hours}"
            elif per.get(sk, 0) >= yt.per_streamer_daily_cap:
                reason = f"{sk} already has {per.get(sk, 0)} uploads in 24h (cap {yt.per_streamer_daily_cap})"
            elif clip_flags(c)["sensitive"]:
                reason = "sensitive: check it against platform rules, then post it by hand"
            elif clip_source(c) != "ai" and not getattr(yt, "autopost_heuristic", False):
                reason = "held for review: no AI title (post it by hand with `post <id>` if it is good)"
        out.append((c, pr, reason))
    out.sort(key=lambda t: -t[1])
    return out


def next_pending(store, yt, now: float | None = None) -> dict | None:
    for c, _pr, reason in rank_pending(store, yt, now):
        if not reason:
            return c
    return None


def upload_to(cfg, acct: dict, clip: dict, dry_run: bool = False) -> tuple[str, str] | None:
    """Upload one clip to one YouTube account. Returns (video_id, url); None for a dry run."""
    body = build_body(cfg, clip, acct)
    if dry_run:
        print(f"(account: {acct['id']} = {acct.get('name')})")
        print(f"--- DRY RUN {clip['id']} ({clip['path']}) ---")
        print(json.dumps({"part": "snippet,status", "body": body, "media": clip["path"],
                          "mimetype": "video/mp4", "resumable": True}, indent=2))
        return None
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    service = build("youtube", "v3", credentials=credentials_for(cfg, acct), cache_discovery=False)
    media = MediaFileUpload(clip["path"], mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = service.videos().insert(part="snippet,status", body=body, media_body=media)
    try:
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
    except HttpError as e:
        if e.resp.status == 403:
            try:
                reasons = {x.get("reason") for x in json.loads(e.content.decode()).get("error", {}).get("errors", [])}
            except Exception:
                reasons = set()
            if reasons & {"quotaExceeded", "uploadLimitExceeded"}:
                raise QuotaExceeded(",".join(sorted(reasons))) from e
        raise type(e)(e.resp, secrets.scrub(e.content.decode("utf-8", "replace")).encode(), e.uri) from None
    vid = resp["id"]
    return vid, f"https://youtube.com/shorts/{vid}"


def upload(cfg, clip: dict, dry_run: bool = False, channel: str | None = None) -> tuple[str, str] | None:
    """Compatibility wrapper: upload to the account of an old channel name (default: the clip's own channel).
    The caller records the post (store.mark_post_done / mark_uploaded)."""
    channel = channel or clip_channel(clip)
    acct = legacy_account(cfg, channel)
    if acct is None:
        raise RuntimeError(f"YouTube channel {channel!r} not authorised: no such account. Connect it on the Accounts page")
    return upload_to(cfg, acct, clip, dry_run=dry_run)


def seconds_until_pacific_midnight(now: datetime | None = None) -> float:
    tz = ZoneInfo("America/Los_Angeles")
    now = (now or datetime.now(tz)).astimezone(tz)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return (nxt - now).total_seconds()
