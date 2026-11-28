"""Multi-account posting engine: per-account eligibility, caps and pacing, one worker thread per account, and the
manual "post this clip to these accounts" path used by the review page.

Rules in short: a clip is posted to an account at most once (the posts table claim is atomic). Auto accounts pick the
best eligible clip when their gap, quiet hours and daily cap allow. Manual posts ignore criteria, gaps, quiet hours and
the user's own daily number, but never the platform ceiling.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from . import accounts, instagram, notify, secrets, watermark, youtube

log = logging.getLogger("clipper.posting")

TICK_S = {"youtube": 15.0, "instagram": 30.0}
IG_PAUSE_S = 3600.0
SETUP_PAUSE_S = 3600.0
FAIL_BACKOFF_S = 600.0
SYNC_EVERY_S = 10.0
DAY = 86400.0


class PostError(RuntimeError):
    """A post failed; the message is already scrubbed of secrets."""


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def account_lock(account_id: str) -> threading.Lock:
    """One upload at a time per account (manual posts and the auto worker share it)."""
    with _locks_guard:
        return _locks.setdefault(account_id, threading.Lock())


# ---------------------------------------------------------------- clip facts
def _ai(clip: dict) -> dict:
    try:
        return json.loads(clip.get("ai_json") or "{}") or {}
    except ValueError:
        return {}


_lang_cache: dict = {"key": None, "at": 0.0, "map": {}}


def _stream_langs(cfg) -> dict[str, str]:
    """stream_key -> spoken language from the configured streams (cached 30 s)."""
    key = (tuple(cfg.streams), id(cfg))
    now = time.time()
    if _lang_cache["key"] == key and now - _lang_cache["at"] < 30:
        return _lang_cache["map"]
    m: dict[str, str] = {}
    try:
        from .sources import parse_all
        for s in parse_all(cfg):
            m[s.key] = str(s.lang or "en").lower()
    except Exception:  # noqa: BLE001
        pass
    _lang_cache.update(key=key, at=now, map=m)
    return m


def clip_lang(cfg, clip: dict) -> str:
    """Spoken language of the clip's stream: the AI record if it has one, else the stream's configured lang."""
    d = _ai(clip)
    if d.get("lang"):
        return str(d["lang"]).lower()
    return _stream_langs(cfg).get(str(clip.get("stream_key") or clip.get("channel") or ""), "en")


def clip_layout(clip: dict) -> str:
    return str(_ai(clip).get("layout") or "")


def _streamer_names(clip: dict) -> set[str]:
    out = {str(clip.get(k) or "").strip().lower() for k in ("display_name", "stream_key", "channel")}
    key = str(clip.get("stream_key") or clip.get("channel") or "")
    if "-" in key:
        out.add(key.split("-", 1)[1].lower())
    out.discard("")
    return out


def legacy_channel(acct: dict) -> str:
    """Old channel name for a YouTube account id (yt-main -> main)."""
    return acct["id"][3:] if acct["id"].startswith("yt-") else acct["id"]


# ---------------------------------------------------------------- eligibility / ranking / caps
def eligible(cfg, acct: dict, clip: dict, store, now: float | None = None, posts: list[dict] | None = None) -> tuple[bool, str]:
    """May this account auto-post this clip? Criteria only: caps, gaps and quiet hours are the worker's business."""
    now = now or time.time()
    crit = acct.get("criteria") or {}
    if clip.get("status") != "pending":
        return False, f"clip is {clip.get('status')}"
    if not Path(clip.get("path") or "").is_file():
        return False, "video file is missing"
    posts = store.posts_for_clip(clip["id"]) if posts is None else posts
    mine = next((p for p in posts if p["account_id"] == acct["id"]), None)
    if mine and mine["status"] in ("posted", "posting", "queued"):
        return False, f"already {mine['status']} on this account"
    if mine and mine["status"] == "failed":
        return False, "a previous attempt failed: post it by hand"
    if crit.get("skip_if_on_platform", True) and any(
            p["platform"] == acct["platform"] and p["status"] in ("posted", "posting") for p in posts):
        return False, f"already on another {acct['platform']} account"
    f = youtube.clip_flags(clip)
    if f["sensitive"]:
        return False, "sensitive: check it against platform rules, then post it by hand"
    if youtube.clip_source(clip) != "ai" and not getattr(cfg.youtube, "autopost_heuristic", False):
        return False, "held for review: no AI title"
    if float(clip.get("score") or 0.0) < float(crit.get("min_score", 0)):
        return False, f"score {clip.get('score')} < {crit.get('min_score')}"
    if crit.get("bangers_only") and not f["banger"]:
        return False, "not a banger"
    streamers = [s.lower() for s in crit.get("streamers") or []]
    if streamers and not (_streamer_names(clip) & set(streamers)):
        return False, "streamer not in this account's list"
    lang = clip_lang(cfg, clip)
    langs = [x.lower() for x in crit.get("langs") or []]
    if langs and lang not in langs:
        return False, f"language {lang} not in {','.join(langs)}"
    if lang in [x.lower() for x in crit.get("exclude_langs") or []]:
        return False, f"language {lang} is excluded"
    layouts = crit.get("layouts") or []
    if layouts and clip_layout(clip) not in layouts:
        return False, f"layout {clip_layout(clip) or 'unknown'} not wanted"
    origin = clip.get("origin") or "live"
    if origin not in (crit.get("origins") or ["live", "vod"]):
        return False, f"{origin} clips not wanted"
    age_h = (now - (clip.get("created_wall") or now)) / 3600.0
    if age_h > float(crit.get("max_age_hours", 24)):
        return False, f"age {age_h:.1f}h > {crit.get('max_age_hours')}h"
    return True, ""


def rank(cfg, acct: dict, store, now: float | None = None) -> list[tuple[dict, float]]:
    """Eligible pending clips for this account, best first: score x freshness half-life x banger/star boosts."""
    now = now or time.time()
    clips = store.list("pending")
    posts = store.posts_for_clips([c["id"] for c in clips])
    out = []
    for c in clips:
        ok, _why = eligible(cfg, acct, c, store, now, posts.get(c["id"], []))
        if ok:
            out.append((c, youtube.priority(c, cfg.youtube, now)))
    out.sort(key=lambda t: -t[1])
    return out


def cap_today(acct: dict, store, now: float | None = None) -> int:
    """Daily number for the account: ramp (week 1, 2, 3+ counted from ramp_start or its first post), clamped by the
    user's posts_per_day and the platform ceiling."""
    now = now or time.time()
    lim = acct.get("limits") or {}
    ceil = accounts.CEILING.get(acct["platform"], 100)
    cap = min(int(lim.get("posts_per_day", 10)), ceil)
    ramp = [int(x) for x in lim.get("ramp") or []]
    if not ramp:
        return cap
    start = None
    rs = str(lim.get("ramp_start") or "").strip()
    if rs:
        try:
            start = datetime.fromisoformat(rs).timestamp()
        except ValueError:
            start = None
    if start is None:
        start = store.first_post_wall(acct["id"])
    if start is None:
        return min(cap, ramp[0], ceil)
    week = max(0, int((now - start) // (7 * DAY)))
    return min(cap, ramp[min(week, len(ramp) - 1)], ceil)


def _lim(acct: dict) -> SimpleNamespace:
    """The account's limits under the names youtube.quiet_until / next_gap_seconds expect."""
    lim = acct.get("limits") or {}
    return SimpleNamespace(min_minutes_between_posts=float(lim.get("min_gap_min", 20)),
                           max_minutes_between_posts=float(lim.get("max_gap_min", 60)),
                           quiet_hours=lim.get("quiet_hours", ""), quiet_tz=lim.get("quiet_tz", "America/New_York"))


def quiet_until(acct: dict, now: float | None = None) -> float | None:
    return youtube.quiet_until(_lim(acct), now)


def gap_seconds(acct: dict, store, now: float | None = None) -> float:
    """Random gap that spreads the day's cap over the posting hours, clamped to [min_gap, max_gap]."""
    return youtube.next_gap_seconds(_lim(acct), cap_today(acct, store, now))


def route_youtube(cfg, clip: dict, channel: str | None = None) -> dict | None:
    """The YouTube account a clip belongs on: the old channel name if given, else the account whose language or
    streamer list matches, else the account the cutter chose (yt_channel), else yt-main, else the first one."""
    yts = accounts.list(cfg, "youtube")
    if not yts:
        return None
    by_id = {a["id"]: a for a in yts}
    if channel:
        return by_id.get(channel) or by_id.get("yt-" + channel)
    lang = clip_lang(cfg, clip)
    names = _streamer_names(clip)
    for a in yts:
        crit = a.get("criteria") or {}
        langs = [x.lower() for x in crit.get("langs") or []]
        streamers = [x.lower() for x in crit.get("streamers") or []]
        if (langs and lang in langs) or (streamers and names & set(streamers)):
            return a
    want = youtube.clip_channel(clip)
    cand = by_id.get("yt-" + want) or by_id.get(want)
    if cand and not (cand.get("criteria") or {}).get("langs"):
        return cand
    for a in yts:
        if lang not in [x.lower() for x in (a.get("criteria") or {}).get("exclude_langs") or []] \
                and not (a.get("criteria") or {}).get("langs"):
            return a
    return by_id.get("yt-main") or yts[0]


# ---------------------------------------------------------------- one post
def _send(cfg, acct: dict, clip: dict, progress=None) -> tuple[str, str]:
    try:   # burned-in watermark is made per account at post time; the master clip stays clean
        clip = dict(clip, path=str(watermark.path_for(cfg, clip, acct)))
    except Exception as e:  # noqa: BLE001
        log.warning("watermark failed for %s on %s, posting the clean clip: %s", clip.get("id"), acct.get("id"),
                    secrets.scrub(e)[:300])
    if acct["platform"] == "youtube":
        r = youtube.upload_to(cfg, acct, clip)
    else:
        r = instagram.publish_to(cfg, acct, clip, progress=progress)
    return str(r[0]), str(r[1])


SETUP_ERRORS = (youtube.SetupNeeded, instagram.SetupNeeded, instagram.IGAuthError)


def is_setup_error(e: BaseException) -> bool:
    return isinstance(e, SETUP_ERRORS)


def post_one(cfg, store, acct: dict, clip: dict, manual: bool = False, progress=None, claimed: bool = False) -> tuple[str, str]:
    """Claim, post and record one clip on one account. Raises QuotaExceeded / IGRateLimit (nothing is recorded as a
    failure), setup errors, or PostError(scrubbed message) after recording the failure and notifying."""
    cid, aid, plat = clip["id"], acct["id"], acct["platform"]
    if not claimed and not store.claim_post(cid, aid, plat, manual):
        raise PostError("this clip is already posted or being posted on that account")
    if plat == "instagram":
        store.mirror_ig_posting(cid)
    name = acct.get("name") or aid
    try:
        with account_lock(aid):
            remote_id, url = _send(cfg, acct, clip, progress)
    except (youtube.QuotaExceeded, instagram.IGRateLimit) as e:
        store.release_post(cid, aid, requeue=manual, note=secrets.scrub(e)[:300])
        if plat == "instagram":
            store.clear_ig_mirror(cid, secrets.scrub(e)[:300])
            instagram.PROGRESS.pop(cid, None)
        raise
    except Exception as e:  # noqa: BLE001
        msg = secrets.scrub(e)[:500] or e.__class__.__name__
        if plat == "instagram":
            instagram.PROGRESS.pop(cid, None)
        if is_setup_error(e) and not manual:
            store.release_post(cid, aid, requeue=False)      # not the clip's fault: it can go once reconnected
            if plat == "instagram":
                store.clear_ig_mirror(cid, msg)
            raise type(e)(msg) from None
        store.mark_post_failed(cid, aid, msg)
        log.warning("post to %s failed for %s: %s", aid, cid, msg)
        ev = "ig_failed" if plat == "instagram" else "upload_failed"
        notify.count("upload_failed")
        notify.send(cfg, ev, f"Post to {name} failed", f"{(clip.get('title') or cid)[:80]}: {msg[:120]}")
        if is_setup_error(e):
            raise type(e)(msg) from None
        raise PostError(msg) from None
    store.mark_post_done(cid, aid, remote_id, url, legacy_channel(acct) if plat == "youtube" else None)
    if plat == "instagram":
        instagram.PROGRESS.pop(cid, None)
    notify.count("ig_uploaded" if plat == "instagram" else "uploaded", clip.get("stream_key") or clip.get("channel"))
    notify.send(cfg, "ig_uploaded" if plat == "instagram" else "uploaded", f"Posted to {name}",
                clip.get("title") or cid, subtitle=url)
    return remote_id, url


def _manual_block(cfg, store, acct: dict | None, clip: dict) -> str:
    """Why a manual post to this account is refused ("" = fine)."""
    if acct is None:
        return "no such account"
    if not acct.get("enabled", True):
        return "this account is turned off"
    st = accounts.state(cfg, acct)
    if st == "not_connected":
        return "account is not connected"
    if st == "expired":
        return "the sign-in has expired: reconnect it"
    p = store.get_post(clip["id"], acct["id"])
    if p and p["status"] in ("posted", "posting"):
        return f"already {p['status']} on this account"
    ceil = accounts.CEILING.get(acct["platform"], 100)
    if store.posts_since(acct["id"], time.time() - DAY) >= ceil:
        return f"platform limit reached ({ceil} posts in 24 hours)"
    return ""


def post_now(cfg, store, clip_id: str, account_ids, queue: bool = False, progress=None) -> dict:
    """Post one clip to the chosen accounts right now. Claims each post (manual) and uploads in background threads,
    one at a time per account. Returns immediately:
        {"accepted": [ids], "rejected": [{"account_id", "reason"}], "threads": [...], "wait": callable(timeout)}
    queue=True only leaves the posts for the running clipper's account workers (they go first, ignoring gaps)."""
    clip = store.get(clip_id)
    out: dict = {"accepted": [], "rejected": [], "threads": []}
    if not clip:
        return {**out, "rejected": [{"account_id": a, "reason": "no such clip"} for a in account_ids]}
    if clip["status"] in ("skipped",) or not Path(clip.get("path") or "").is_file():
        return {**out, "rejected": [{"account_id": a, "reason": "clip has no video to post"} for a in account_ids]}
    seen: set[str] = set()
    for aid in account_ids:
        if aid in seen:
            continue
        seen.add(aid)
        acct = accounts.get(cfg, aid)
        why = _manual_block(cfg, store, acct, clip)
        if not why:
            ok = (store.queue_post if queue else store.claim_post)(clip_id, aid, acct["platform"], True)
            if not ok:
                why = "already queued, posting or posted on this account"
        if why:
            out["rejected"].append({"account_id": aid, "reason": why})
            continue
        out["accepted"].append(aid)
        if not queue and acct["platform"] == "instagram":
            store.mirror_ig_posting(clip_id)       # the page follows ig_status while the thread runs
        if not queue:
            t = threading.Thread(target=_run_claimed, args=(cfg, store, acct, clip_id, progress), daemon=True,
                                 name=f"post-{aid}")
            out["threads"].append(t)
            t.start()

    def wait(timeout: float | None = None) -> bool:
        end = None if timeout is None else time.time() + timeout
        for t in out["threads"]:
            t.join(None if end is None else max(0.0, end - time.time()))
        return not any(t.is_alive() for t in out["threads"])
    out["wait"] = wait
    return out


def _run_claimed(cfg, store, acct, clip_id, progress=None):
    try:
        clip = store.get(clip_id)
        post_one(cfg, store, acct, clip, manual=True, progress=progress, claimed=True)
    except Exception as e:  # noqa: BLE001  (post_one already recorded it)
        if not isinstance(e, (PostError,)):
            log.warning("manual post to %s for %s did not complete: %s", acct["id"], clip_id, secrets.scrub(e)[:200])
            try:   # a quota / setup error leaves the row requeued or released: say why on the page
                if is_setup_error(e):
                    store.mark_post_failed(clip_id, acct["id"], secrets.scrub(e)[:500])
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- the worker
class AccountWorker(threading.Thread):
    """One thread per enabled account. Each tick: queued manual posts first, then (auto mode) the next best clip."""

    def __init__(self, cfg, store, account_id: str, stop: threading.Event | None = None):
        super().__init__(daemon=True, name=f"acct-{account_id}")
        self.cfg, self.store, self.account_id = cfg, store, account_id
        self.stop_evt = stop or threading.Event()
        acct = accounts.get(cfg, account_id) or {"platform": "youtube"}
        self.tick_s = TICK_S.get(acct["platform"], 30.0)
        self.next_allowed: float | None = None
        self.paused_until = 0.0
        self.paused_reason = ""
        self._quiet_logged = False
        self._setup_pause = False

    # -- helpers
    def _acct(self) -> dict | None:
        return accounts.get(self.cfg, self.account_id)

    def effective_mode(self, acct: dict) -> str:
        forced = acct["platform"] == "youtube" and bool((self.cfg.cli_overrides or {}).get("youtube", {}).get("autopost"))
        return "auto" if forced else acct.get("mode", "manual")

    def _publish_state(self, acct: dict, mode: str):
        nxt = None
        if mode == "auto":
            now = time.time()
            nxt = max(self.next_allowed or now, self.paused_until)
            q = quiet_until(acct, nxt)
            if q:
                nxt = max(nxt, q)
        try:
            accounts.set_runtime(self.cfg, self.account_id, next_post_wall=None if nxt is None else round(nxt),
                                 paused_until=round(self.paused_until) if self.paused_until > time.time() else None,
                                 paused_reason=self.paused_reason if self.paused_until > time.time() else None)
        except Exception:  # noqa: BLE001
            log.debug("runtime state not written")

    def _pause(self, seconds: float, reason: str, error: str | None = None):
        self.paused_until = time.time() + seconds
        self.paused_reason = reason
        self._setup_pause = bool(error)
        log.warning("%s paused for %.0f min: %s", self.account_id, seconds / 60, reason)
        if error:
            try:
                accounts.set_runtime(self.cfg, self.account_id, error=error)
            except Exception:  # noqa: BLE001
                pass

    def _notify_setup(self, acct: dict, msg: str):
        notify.send(self.cfg, "ig_login" if acct["platform"] == "instagram" else "login",
                    f"Operator Clipper: {acct.get('name') or acct['id']} needs attention", msg[:200], dedupe_s=6 * 3600)

    def _on_error(self, acct: dict, e: BaseException):
        msg = secrets.scrub(e)[:300]
        if isinstance(e, youtube.QuotaExceeded):
            wait = youtube.seconds_until_pacific_midnight()
            self._pause(wait, "YouTube daily upload limit reached; resumes at midnight Pacific")
            return
        if isinstance(e, instagram.IGRateLimit):
            self._pause(IG_PAUSE_S, "Instagram publishing limit reached; trying again in an hour")
            return
        if is_setup_error(e):
            self._pause(SETUP_PAUSE_S, "needs reconnecting", error=msg or "needs reconnecting")
            self._notify_setup(acct, msg)
            return
        self.next_allowed = time.time() + FAIL_BACKOFF_S      # post_one recorded and notified; do not hammer

    def _run_post(self, acct: dict, clip: dict, manual: bool, claimed: bool) -> bool:
        try:
            _rid, url = post_one(self.cfg, self.store, acct, clip, manual=manual, claimed=claimed)
        except Exception as e:  # noqa: BLE001
            self._on_error(acct, e)
            return False
        if self.paused_reason or accounts.runtime(self.cfg, self.account_id).get("error"):
            self.paused_reason = ""
            accounts.set_runtime(self.cfg, self.account_id, error=None)
        log.info("%s posted %s -> %s", self.account_id, clip["id"], url)
        return True

    # -- one pass (called every tick; tests call it directly)
    def tick(self, now: float | None = None):
        cfg, store = self.cfg, self.store
        acct = self._acct()
        if not acct or not acct.get("enabled", True):
            return
        now = now or time.time()
        if self.paused_until and now >= self.paused_until:
            self.paused_until, self.paused_reason = 0.0, ""
            accounts.set_runtime(cfg, acct["id"], paused_until=None, paused_reason=None)
        if self._setup_pause and now < self.paused_until and accounts.state(cfg, acct, now) == "connected" \
                and not accounts.runtime(cfg, acct["id"]).get("error"):
            self.paused_until, self.paused_reason, self._setup_pause = 0.0, "", False     # reconnected: resume now
            accounts.set_runtime(cfg, acct["id"], paused_until=None, paused_reason=None)
        if now < self.paused_until:
            return
        mode = self.effective_mode(acct)
        st = accounts.state(cfg, acct, now)
        if st in ("not_connected", "expired"):
            msg = "not connected" if st == "not_connected" else "sign-in expired; reconnect it"
            self._pause(SETUP_PAUSE_S, msg, error=msg)
            if mode == "auto" or store.queued_manual(acct["id"]):
                self._notify_setup(acct, msg)
            self._publish_state(acct, mode)
            return
        ceil = accounts.CEILING.get(acct["platform"], 100)
        # 1. manual posts waiting for this worker (ignore gap, quiet hours and the user's number; never the ceiling)
        for p in store.queued_manual(acct["id"]):
            if store.posts_since(acct["id"], now - DAY) >= ceil:
                break
            if self.stop_evt.is_set() or time.time() < self.paused_until:
                break
            clip = store.get(p["clip_id"])
            if not clip or not store.claim_post(p["clip_id"], acct["id"], acct["platform"], True):
                continue
            if not Path(clip.get("path") or "").is_file():
                store.mark_post_failed(clip["id"], acct["id"], "video file is missing")
                continue
            self._run_post(acct, clip, manual=True, claimed=True)
        if mode != "auto" or time.time() < self.paused_until:
            self._publish_state(acct, mode)
            return
        # 2. auto: gap, quiet hours, daily cap, per-streamer cap
        lim = acct.get("limits") or {}
        if self.next_allowed is None:
            last = store.last_post_wall(acct["id"])
            self.next_allowed = (last + float(lim.get("min_gap_min", 20)) * 60) if last else now
        if now < self.next_allowed:
            self._publish_state(acct, mode)
            return
        q = quiet_until(acct, now)
        if q:
            if not self._quiet_logged:
                log.info("%s quiet hours (%s %s): paused until %s", acct["id"], lim.get("quiet_hours"), lim.get("quiet_tz"),
                         datetime.fromtimestamp(q).strftime("%H:%M"))
                self._quiet_logged = True
            self._publish_state(acct, mode)
            return
        self._quiet_logged = False
        if store.posts_since(acct["id"], now - DAY) >= cap_today(acct, store, now):
            self._publish_state(acct, mode)
            return
        per = store.posts_by_stream_since(acct["id"], now - DAY)
        cap_s = int(lim.get("per_streamer_daily", 5))
        for clip, _pr in rank(cfg, acct, store, now):
            if per.get(clip.get("stream_key") or clip["channel"], 0) >= cap_s:
                continue
            if self._run_post(acct, clip, manual=False, claimed=False):
                self.next_allowed = time.time() + gap_seconds(acct, store)
                log.info("%s next post not before %s", acct["id"], datetime.fromtimestamp(self.next_allowed).strftime("%H:%M"))
            break
        self._publish_state(acct, mode)

    def run(self):
        while not self.stop_evt.wait(self.tick_s):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("%s worker error", self.account_id)


# ---------------------------------------------------------------- engine (lives in the watcher)
class PostingEngine:
    """Starts and stops one AccountWorker per enabled account as data/accounts.json changes."""

    def __init__(self, cfg, store, stop: threading.Event):
        self.cfg, self.store, self.stop_evt = cfg, store, stop
        self.workers: dict[str, AccountWorker] = {}
        self._stamp = -1
        self._thread: threading.Thread | None = None

    def start(self):
        accounts.migrate_if_needed(self.cfg, self.store)
        n = self.store.reset_stuck_posts()
        if n:
            log.info("%d interrupted post(s) marked failed (retry them by hand)", n)
        self.sync()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="posting-engine")
        self._thread.start()
        threading.Thread(target=self._maintenance, daemon=True, name="posting-maintenance").start()

    def sync(self):
        st = accounts.stamp(self.cfg)
        if st == self._stamp and self.workers:
            return
        self._stamp = st
        want = {a["id"] for a in accounts.list(self.cfg) if a.get("enabled", True)
                and a.get("platform") in ("youtube", "instagram")}
        for aid in sorted(want - self.workers.keys()):
            w = AccountWorker(self.cfg, self.store, aid)
            self.workers[aid] = w
            w.start()
            log.info("posting worker started for %s", aid)
        for aid in sorted(self.workers.keys() - want):
            self.workers.pop(aid).stop_evt.set()
            log.info("posting worker stopped for %s", aid)

    def _loop(self):
        while not self.stop_evt.wait(SYNC_EVERY_S):
            try:
                self.sync()
            except Exception:  # noqa: BLE001
                log.exception("posting engine sync failed")
        self.stop_all()

    def _maintenance(self):
        """Hourly: learn / check Instagram token expiry per connection and warn before it runs out."""
        first = True
        while first or not self.stop_evt.wait(3600):
            first = False
            for conn in accounts.connections(self.cfg):
                try:
                    instagram.ensure_fresh_connection(self.cfg, conn, instagram._notify_fn(self.cfg))
                except Exception as e:  # noqa: BLE001
                    log.warning("Instagram token check failed: %s", secrets.scrub(e)[:200])

    def stop_all(self):
        for w in list(self.workers.values()):
            w.stop_evt.set()

    @property
    def autopost(self) -> bool:
        return any(w.effective_mode(a) == "auto" for w in self.workers.values() if (a := w._acct()))

    @property
    def next_allowed(self):
        vals = [w.next_allowed for w in self.workers.values() if w.next_allowed]
        return min(vals) if vals else None

    def status(self) -> list[dict]:
        now = time.time()
        return [summary(self.cfg, self.store, a, now, watcher_running=True) for a in accounts.list(self.cfg)]


# ---------------------------------------------------------------- summaries for the page and the CLI
def summary(cfg, store, acct: dict, now: float | None = None, watcher_running: bool = False, with_queue: bool = True) -> dict:
    """Per-account status without secrets: state, today n / cap, next post time, pause reason, warnings, ceiling."""
    now = now or time.time()
    rt = accounts.runtime(cfg, acct["id"])
    st = accounts.state(cfg, acct, now)
    auto = acct.get("mode") == "auto"
    paused = rt.get("paused_reason") if float(rt.get("paused_until") or 0) > now else ""
    out = accounts.public(cfg, acct)
    out.update(state=st, error=rt.get("error") or "", today=store.posts_since(acct["id"], now - DAY),
               cap=cap_today(acct, store, now), ceiling=accounts.CEILING.get(acct["platform"], 100),
               next_post_wall=(rt.get("next_post_wall") if (auto and watcher_running and acct.get("enabled", True)) else None),
               paused_reason=paused or "", warnings=accounts.warnings_for(acct), watcher_running=bool(watcher_running),
               login_days_left=accounts.login_days_left(cfg, acct, now),
               watermark_effective=watermark.preview_text(cfg, acct) or "")
    if with_queue and auto:
        try:
            out["queue"] = [{"id": c["id"], "title": c.get("title") or "", "score": c.get("score"),
                             "streamer": c.get("display_name") or c.get("channel") or ""}
                            for c, _p in rank(cfg, acct, store, now)[:5]]
        except Exception:  # noqa: BLE001
            out["queue"] = []
    return out
