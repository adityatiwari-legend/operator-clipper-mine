"""Instagram Reels posting (Instagram API with Facebook Login for Business): per-connection tokens, resumable
publish, token probing for the Accounts page. Standard library only. The per-account posting threads live in
posting.py.

An access token lives only in the secret store (name meta:<connection id>). It is sent in an Authorization header
and is masked in every error message (secrets.scrub).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from . import accounts, export, secrets, youtube

log = logging.getLogger("clipper.instagram")

CAPTION_MAX = 2200
MAX_HASHTAGS = 30
GRAPH = "https://graph.facebook.com"
RUPLOAD = "https://rupload.facebook.com/ig-api-upload"
TOKEN_LIFETIME_S = 60 * 86400
WARN_WHEN_LEFT_DAYS = 7.0
PERMISSIONS = ("instagram_basic, instagram_content_publish, instagram_manage_insights, pages_show_list, "
               "pages_read_engagement, business_management")
RENEW_STEPS = ("To renew: Graph API Explorer -> pick the app, add the permissions, Generate Access Token; then "
               "Access Token Debugger -> paste it -> Extend Access Token; paste the long-lived token on the Accounts "
               "page (see INSTAGRAM_SETUP.md, steps 4 and 5).")
POLL_EVERY_S = 5.0
POLL_TIMEOUT_S = 600.0
RATE_LIMIT_PAUSE_S = 3600.0

# in-memory progress text per clip id (read by the review page)
PROGRESS: dict[str, str] = {}
_token_lock = threading.RLock()


class IGError(Exception):
    pass


class IGRateLimit(IGError):
    pass


class IGAuthError(IGError):
    pass


class SetupNeeded(IGError):
    pass


SETUP_NEEDED = ("Instagram is not connected yet: paste the token on the Accounts page. "
                "Follow INSTAGRAM_SETUP.md, then run `ig-check`.")


# ---------------------------------------------------------------- masking + HTTP layer
def mask(text, *token_values) -> str:
    """Mask the given token values and anything token-shaped (the secret store's scrub)."""
    return secrets.scrub(secrets.mask(text, *token_values))


def _open(req: urllib.request.Request, timeout: float):
    """The only place that touches the network (tests replace it). Returns (status, body bytes)."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        raise IGError(f"network error: {e.reason}") from None
    except (TimeoutError, OSError) as e:
        raise IGError(f"network error: {e.__class__.__name__}") from None


def _sleep(s: float):
    time.sleep(s)


RATE_CODES = {4, 17, 32, 613, 80002, 80006, 9}
AUTH_CODES = {190, 102}


def _raise_graph(status: int, data, token: str):
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        raise IGError(f"HTTP {status}")
    code = err.get("code")
    msg = mask(err.get("error_user_msg") or err.get("message") or "error", token)[:300]
    full = f"Instagram error {code}: {msg}" if code is not None else f"Instagram error: {msg}"
    low = msg.lower()
    if status == 429 or code in RATE_CODES or ("limit" in low and ("rate" in low or "publish" in low or "reached" in low)):
        raise IGRateLimit(full)
    if code in (10, 200, 283) or "permission" in low:
        raise IGAuthError(full + f" (missing permission? the token needs: {PERMISSIONS})")
    if code in AUTH_CODES:
        raise IGAuthError(full + " (token invalid or expired). " + RENEW_STEPS)
    raise IGError(full)


def _call(method: str, url: str, token: str, form: dict | None = None, body: bytes | None = None,
          headers: dict | None = None, timeout: float = 60.0, scheme: str = "Bearer", query_token: bool = False):
    """One API call. Token goes in the Authorization header (query only when the endpoint requires it)."""
    h = dict(headers or {})
    data = body
    if form is not None:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if query_token:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"access_token": token})
    elif scheme:
        h["Authorization"] = f"{scheme} {token}"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    status, raw = _open(req, timeout)
    try:
        parsed = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        parsed = {}
    if status >= 400 or (isinstance(parsed, dict) and "error" in parsed):
        _raise_graph(status, parsed, token)
    return parsed


# ---------------------------------------------------------------- connections (token per Meta login)
NEVER_S = 3650 * 86400


def connection_token(cfg, conn: dict) -> str:
    tok = secrets.get(conn.get("secret") or "")
    if not tok:
        raise SetupNeeded("This Meta connection has no token. Paste a token on the Accounts page.")
    return tok


def first_account(cfg) -> dict | None:
    return next(iter(accounts.list(cfg, "instagram")), None)


def _need(cfg, acct: dict | None = None) -> tuple[dict, dict]:
    acct = acct or first_account(cfg)
    if not acct:
        raise SetupNeeded("Instagram is not connected yet: paste a token on the Accounts page (INSTAGRAM_SETUP.md).")
    conn = accounts.acct_connection(cfg, acct)
    if not conn:
        raise SetupNeeded(f"{acct.get('name') or acct['id']} has no Meta connection.")
    return acct, conn


def connected(cfg) -> bool:
    """True when an enabled Instagram account has a token (no network)."""
    try:
        return any(a.get("enabled", True) and accounts.state(cfg, a) in ("connected", "error")
                   for a in accounts.list(cfg, "instagram"))
    except Exception:  # noqa: BLE001
        return False


def load_token(cfg) -> dict | None:
    """Compatibility: a record {token, expires_at, user_id, username, token_kind} for the first Instagram account,
    or None. (Only code may use the token.) No network."""
    acct = first_account(cfg)
    if not acct:
        return None
    conn = accounts.acct_connection(cfg, acct)
    tok = secrets.get(conn["secret"]) if conn else None
    if not tok:
        return None
    exp = conn.get("expires")
    return {"token": tok, "user_id": acct.get("remote_id"), "username": str(acct.get("handle") or "").lstrip("@") or None,
            "expires_at": float(exp) if exp else time.time() + NEVER_S, "expires_estimated": False,
            "token_kind": conn.get("token_kind")}


def days_left(rec_or_conn: dict | None, now: float | None = None) -> float | None:
    """Days until the token expires. Accepts a load_token() record (expires_at) or a connection (expires; None = never)."""
    if not rec_or_conn:
        return None
    exp = rec_or_conn.get("expires_at") if "expires_at" in rec_or_conn else rec_or_conn.get("expires")
    if not exp:
        return NEVER_S / 86400.0
    return (float(exp) - (now or time.time())) / 86400.0


def read_expiry(cfg, token: str) -> float | None:
    """GET /debug_token -> real expiry (epoch) or None for a token that never expires."""
    url = f"{GRAPH}/{cfg.instagram.api_version}/debug_token?" + urllib.parse.urlencode({"input_token": token})
    d = (_call("GET", url, token).get("data") or {})
    if d.get("is_valid") is False:
        raise IGAuthError("Meta says this token is not valid (expired or revoked). " + RENEW_STEPS)
    exp = int(d.get("expires_at") or 0)
    return float(exp) if exp else None


def probe_token(cfg, token: str) -> dict:
    """What can this token reach? -> {"accounts": [{id, username, picture, page}], "token_kind", "expires"}.
    Raises IGError (scrubbed) when the token does not work or lists no Instagram account."""
    ver = cfg.instagram.api_version
    found, kind = [], "unknown"
    try:   # Unified login (system-user token): shared Instagram accounts directly
        d = _call("GET", f"{GRAPH}/{ver}/me/assigned_instagram_accounts?fields=id,username,profile_picture_url&limit=100", token)
        found = [{"id": str(a["id"]), "username": a.get("username") or "", "picture": a.get("profile_picture_url") or "",
                  "page": ""} for a in d.get("data") or [] if isinstance(a, dict) and a.get("id")]
        if found:
            kind = "system_user"
    except IGAuthError:
        raise
    except IGError:
        found = []
    if not found:   # Facebook Login with a linked Page
        url = (f"{GRAPH}/{ver}/me/accounts?fields=name,instagram_business_account"
               "%7Bid,username,profile_picture_url%7D&limit=100")
        d = _call("GET", url, token)
        for pg in d.get("data") or []:
            ig = pg.get("instagram_business_account")
            if isinstance(ig, dict) and ig.get("id"):
                found.append({"id": str(ig["id"]), "username": ig.get("username") or "",
                              "picture": ig.get("profile_picture_url") or "", "page": pg.get("name") or ""})
        if found:
            kind = "user"
    if not found:
        raise IGError("no Instagram account is reachable with this token. Check that the Instagram account is shared with "
                      f"the token and these permissions were granted: {PERMISSIONS}")
    expires = None
    if kind != "system_user":
        try:
            expires = read_expiry(cfg, token)
        except IGAuthError:
            raise
        except IGError:
            expires = time.time() + TOKEN_LIFETIME_S
    return {"accounts": found, "token_kind": kind, "expires": expires}


def ensure_fresh_connection(cfg, conn: dict, notify_send=None) -> dict:
    """Return the connection record with its expiry known. There is no self-refresh on this login route: learn the
    real expiry once, then notify (ig_login) at 7 days left and at expiry. System-user tokens never expire."""
    conn = dict(conn)
    tok = connection_token(cfg, conn)
    if conn.get("token_kind") != "system_user" and not conn.get("expires") and not conn.get("expiry_known"):
        try:
            res = probe_token(cfg, tok)
            conn = accounts.update_connection(cfg, conn["id"], {"token_kind": res["token_kind"], "expires": res["expires"],
                                                                "checked_at": time.time()})
        except IGAuthError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Instagram token check failed: %s", mask(e, tok))
    left = days_left(conn)
    if left is not None and left < WARN_WHEN_LEFT_DAYS and notify_send:
        label = conn.get("label") or conn["id"]
        if left <= 0:
            notify_send("ig_login", f"Operator Clipper: Instagram token expired ({label})",
                        "Instagram posting stopped for this login. Paste a new token on the Accounts page.")
        else:
            notify_send("ig_login", f"Operator Clipper: Instagram token expiring ({label})",
                        f"About {left:.0f} days left. Paste a new token on the Accounts page.")
    return conn


def ensure_fresh(cfg, notify_send=None) -> dict:
    """Compatibility: ensure_fresh_connection for the first Instagram account; returns a load_token() record."""
    _acct, conn = _need(cfg)
    ensure_fresh_connection(cfg, conn, notify_send)
    rec = load_token(cfg)
    if not rec:
        raise SetupNeeded("Instagram is not connected yet.")
    return rec


def whoami(cfg, rec: dict | None = None) -> dict:
    """Compatibility for ig-check: identity of the first Instagram account."""
    acct, conn = _need(cfg)
    tok = connection_token(cfg, conn)
    d = _call("GET", f"{GRAPH}/{cfg.instagram.api_version}/{acct['remote_id']}?fields=id,username", tok)
    return {"user_id": str(d.get("id") or acct["remote_id"]), "username": d.get("username") or acct.get("name"),
            "page_name": "(unified login, no Page)" if conn.get("token_kind") == "system_user" else "Facebook Page",
            "accounts": len(accounts.list(cfg, "instagram"))}


def quota_for(cfg, acct: dict) -> tuple[int, int]:
    """(quota_usage, quota_total) from content_publishing_limit for one Instagram account."""
    _a, conn = _need(cfg, acct)
    tok = connection_token(cfg, conn)
    d = _call("GET", f"{GRAPH}/{cfg.instagram.api_version}/{acct['remote_id']}/content_publishing_limit"
                     "?fields=quota_usage,config", tok)
    row = (d.get("data") or [{}])[0]
    total = int((row.get("config") or {}).get("quota_total") or 100)
    return int(row.get("quota_usage") or 0), total


def quota(cfg, rec: dict | None = None) -> tuple[int, int]:
    """Compatibility: quota of the first Instagram account."""
    return quota_for(cfg, _need(cfg)[0])


INSIGHTS_PERMISSION_HINT = ("needs permission instagram_manage_insights "
                            "(regenerate the Instagram token with it ticked)")
INSIGHT_METRICS = "views,reach,shares,saved,ig_reels_avg_watch_time"


def own_media_stats(cfg, acct: dict, limit: int = 25) -> dict:
    """Read-only: our own recent media of one Instagram account, plus per-reel insights when the token allows.
    Returns {"account_id", "username", "media": [...], "insights_error": str, "error": str}. Never contains a token;
    every error text goes through mask(). Insights stop for the whole call on a permission (#10 / #200) or rate error."""
    out: dict = {"account_id": acct.get("id", ""), "username": str(acct.get("handle") or acct.get("name") or "").lstrip("@"),
                 "media": [], "insights_error": "", "error": ""}
    tok = ""
    try:
        _a, conn = _need(cfg, acct)
        tok = connection_token(cfg, conn)
        ver = cfg.instagram.api_version
        fields = "id,media_product_type,like_count,comments_count,timestamp,permalink,caption"
        d = _call("GET", f"{GRAPH}/{ver}/{acct['remote_id']}/media?fields={fields}&limit={int(limit)}", tok, timeout=30.0)
        for m in (d.get("data") or [])[:int(limit)]:
            if not isinstance(m, dict):
                continue
            out["media"].append({
                "id": str(m.get("id") or ""), "media_product_type": str(m.get("media_product_type") or ""),
                "like_count": int(m.get("like_count") or 0), "comments_count": int(m.get("comments_count") or 0),
                "timestamp": str(m.get("timestamp") or ""), "permalink": str(m.get("permalink") or ""),
                "caption": " ".join(str(m.get("caption") or "").split())[:120]})
    except IGError as e:
        out["error"] = mask(str(e), tok)[:240]
        return out
    except Exception as e:  # noqa: BLE001
        out["error"] = mask(f"{e.__class__.__name__}: {e}", tok)[:240]
        return out
    fails = 0
    for m in out["media"]:
        if m["media_product_type"] not in ("REELS", "VIDEO", ""):
            continue
        try:
            d = _call("GET", f"{GRAPH}/{ver}/{m['id']}/insights?metric={INSIGHT_METRICS}", tok, timeout=30.0)
        except IGAuthError as e:
            if "permission" in str(e).lower() or "#10" in str(e) or "Instagram error 10" in str(e) or "Instagram error 200" in str(e):
                out["insights_error"] = INSIGHTS_PERMISSION_HINT
            else:
                out["insights_error"] = mask(str(e), tok)[:200]
            break
        except IGRateLimit as e:
            out["insights_error"] = "rate limited, insights skipped: " + mask(str(e), tok)[:120]
            break
        except IGError as e:
            fails += 1
            if fails >= 3:
                out["insights_error"] = "insights not available for these media: " + mask(str(e), tok)[:140]
                break
            continue
        for row in d.get("data") or []:
            name = row.get("name")
            vals = row.get("values") or []
            val = vals[0].get("value") if vals and isinstance(vals[0], dict) else row.get("total_value", {}).get("value")
            if name and isinstance(val, (int, float)):
                m[name] = val
    return out


# ---------------------------------------------------------------- caption
def build_caption(clip: dict, cfg=None) -> str:
    """export.social_caption, safely trimmed to Instagram's limits (2,200 chars, 30 hashtags)."""
    cap = export.social_caption(clip, cfg)
    seen = 0

    def keep(m):
        nonlocal seen
        seen += 1
        return m.group(0) if seen <= MAX_HASHTAGS else ""
    cap = re.sub(r"#\w+", keep, cap)
    cap = re.sub(r"[ \t]+\n", "\n", cap).strip()
    if len(cap) > CAPTION_MAX:
        lines = cap.split("\n")
        tail = lines[-1] if lines and lines[-1].lstrip().startswith("#") else ""
        head = cap[: len(cap) - len(tail)].rstrip() if tail else cap
        room = CAPTION_MAX - len(tail) - (2 if tail else 0)
        head = head[: max(0, room - 1)].rstrip() + "…"
        cap = (head + "\n\n" + tail) if tail else head
    return cap[:CAPTION_MAX]


# ---------------------------------------------------------------- publish
def _progress(clip_id: str, text: str, cb=None):
    PROGRESS[clip_id] = text
    log.info("IG %s: %s", clip_id, text)
    if cb:
        cb(text)


def publish_to(cfg, acct: dict, clip: dict, dry_run: bool = False, progress=None) -> tuple[str, str] | None:
    """Publish one clip as a Reel on one Instagram account. Returns (media_id, permalink); None for a dry run."""
    ig = cfg.instagram
    share = bool((acct.get("instagram") or {}).get("share_to_feed", ig.share_to_feed))
    cid = clip["id"]
    caption = build_caption(clip, cfg)
    path = Path(clip.get("path") or "")
    if dry_run:
        size = path.stat().st_size if path.is_file() else 0
        ver = ig.api_version
        print(f"--- IG DRY RUN {cid} to {acct.get('name')} ({path}, {size} bytes) ---")
        print("caption (%d chars):\n%s\n" % (len(caption), caption))
        print("planned steps (nothing is sent):")
        print(f"  1. GET  {GRAPH}/{ver}/<ig user id>/content_publishing_limit  (refuse if the daily quota is full)")
        print(f"  2. POST {GRAPH}/{ver}/<ig user id>/media  media_type=REELS upload_type=resumable "
              f"share_to_feed={'true' if share else 'false'} caption=<above>")
        print(f"  3. POST {RUPLOAD}/{ver}/<container id>  headers: Authorization, offset: 0, file_size: {size}  body: the mp4")
        print(f"  4. GET  {GRAPH}/{ver}/<container id>?fields=id,status,status_code,video_status  every {POLL_EVERY_S:.0f}s until FINISHED")
        print(f"  5. POST {GRAPH}/{ver}/<ig user id>/media_publish  creation_id=<container id>")
        print(f"  6. GET  {GRAPH}/{ver}/<media id>?fields=permalink")
        return None
    if not path.is_file():
        raise IGError(f"video file is missing: {path}")
    cb = progress
    _a, conn = _need(cfg, acct)
    conn = ensure_fresh_connection(cfg, conn, _notify_fn(cfg))
    tok, uid, ver = connection_token(cfg, conn), str(acct["remote_id"]), ig.api_version
    try:
        _progress(cid, "checking quota", cb)
        used, total = quota_for(cfg, acct)
        if used >= total:
            raise IGRateLimit(f"Instagram publishing limit reached ({used}/{total} in 24 h)")
        _progress(cid, "creating upload", cb)
        d = _call("POST", f"{GRAPH}/{ver}/{uid}/media", tok, form={
            "media_type": "REELS", "upload_type": "resumable", "caption": caption,
            "share_to_feed": "true" if share else "false"})
        container = d.get("id")
        if not container:
            raise IGError("Instagram did not return a container id")
        data = path.read_bytes()
        _progress(cid, f"uploading {len(data) / 1e6:.1f} MB", cb)
        up = _call("POST", d.get("uri") or f"{RUPLOAD}/{ver}/{container}", tok, body=data, scheme="OAuth", timeout=600,
                   headers={"offset": "0", "file_size": str(len(data)), "Content-Type": "application/octet-stream"})
        if up.get("success") is False:
            raise IGError("upload rejected: " + mask(up.get("message", ""), tok))
        _progress(cid, "Instagram is processing the video", cb)
        t0 = time.time()
        while True:
            s = _call("GET", f"{GRAPH}/{ver}/{container}?fields=id,status,status_code,video_status", tok)
            code = s.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                break
            if code in ("ERROR", "EXPIRED"):
                raise IGError(f"Instagram rejected the video ({code}): {mask(s.get('status') or 'no details', tok)[:300]}")
            if time.time() - t0 > POLL_TIMEOUT_S:
                raise IGError(f"Instagram still processing after {POLL_TIMEOUT_S / 60:.0f} min (status {code})")
            _sleep(POLL_EVERY_S)
        _progress(cid, "publishing", cb)
        media_id = None
        for attempt in range(3):
            try:
                media_id = _call("POST", f"{GRAPH}/{ver}/{uid}/media_publish", tok, form={"creation_id": container}).get("id")
                break
            except IGRateLimit:
                raise
            except IGError as e:
                if attempt == 2 or "not ready" not in str(e).lower():
                    raise
                _sleep(10)
        if not media_id:
            raise IGError("Instagram did not return a media id")
        try:
            link = _call("GET", f"{GRAPH}/{ver}/{media_id}?fields=permalink", tok).get("permalink")
        except IGError:
            link = None
        link = link or f"https://www.instagram.com/{str(acct.get('handle') or '').lstrip('@')}/"
        _progress(cid, "posted", cb)
        return str(media_id), link
    except IGError as e:
        raise type(e)(mask(e, tok)) from None


def publish_reel(cfg, clip: dict, dry_run: bool = False, progress=None) -> tuple[str, str] | None:
    """Compatibility: publish to the first Instagram account."""
    return publish_to(cfg, _need(cfg)[0], clip, dry_run=dry_run, progress=progress)


def _notify_fn(cfg):
    from . import notify

    def send(event, title, message, subtitle=""):
        notify.send(cfg, event, title, message, subtitle=subtitle, dedupe_s=6 * 3600 if event == "ig_login" else 0)
    return send


def post_clip(cfg, store, clip: dict, progress=None, claimed: bool = False) -> tuple[str, str]:
    """Compatibility (CLI): post to the first Instagram account through the posting engine. Raises IGError."""
    from . import posting
    acct = _need(cfg)[0]
    return posting.post_one(cfg, store, acct, clip, manual=True, progress=progress, claimed=claimed)
