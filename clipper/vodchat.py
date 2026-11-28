"""Chat replay readers for past streams (Twitch VOD, YouTube past live, Kick VOD).

Every reader returns a time ordered list of (offset_seconds, user, text) where offset is seconds from the start of
the video, restricted to [start, end]. They are best effort: short per-request timeouts, a few retries, and a
ChatUnavailable exception (with a readable reason) when the platform gives nothing so the caller can fall back to
audio-only detection. Slow work is split into time slices fetched in parallel (the replay endpoints can seek)."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import sources as srcmod

log = logging.getLogger("clipper.vodchat")

REQ_TIMEOUT = 15
TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"   # the public web player id (same one the site itself sends)
TWITCH_GQL = "https://gql.twitch.tv/gql"
TWITCH_COMMENTS_HASH = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"
TWITCH_COMMENTS_QUERY = ("query($id:ID!,$off:Int){video(id:$id){comments(contentOffsetSeconds:$off)"
                         "{edges{node{id contentOffsetSeconds commenter{login displayName} "
                         "message{fragments{text}}}} pageInfo{hasNextPage}}}}")
# Note: cursor paging now needs a Twitch integrity token; paging by contentOffsetSeconds does not, so the reader
# walks forward by offset (page = ~60 messages, overlapping pages are deduped by message id).

Msg = tuple  # (offset_seconds, user, text)


class ChatUnavailable(Exception):
    """No chat replay for this video (disabled, deleted, blocked or the endpoint changed)."""


class Cancelled(Exception):
    """The job was cancelled / the tool is stopping while a fetch was running."""


def _retry(fn, tries=3, base=0.8, check=None):
    last = None
    for i in range(tries):
        if check:
            check()
        try:
            return fn()
        except Cancelled:
            raise
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404):
                break          # not going to change on retry
            time.sleep(base * (2 ** i) * (3 if e.code == 429 else 1))
        except Exception as e:  # noqa: BLE001 (network hiccup, bad json, timeout)
            last = e
            time.sleep(base * (2 ** i))
    raise last if last else RuntimeError("request failed")


def _slices(start: float, end: float, n: int, min_len: float = 600.0) -> list[tuple[float, float]]:
    span = max(0.0, end - start)
    n = max(1, min(n, int(span // min_len) or 1))
    step = span / n
    return [(start + i * step, start + (i + 1) * step) for i in range(n)]


def _dedupe_sort(rows: list, key_ids: set | None = None) -> list[Msg]:
    out = sorted(rows, key=lambda r: r[0])
    return [(round(t, 3), u, x) for t, u, x in out]


# ---------------------------------------------------------------------------------------------- Twitch
def _twitch_post(body, timeout=REQ_TIMEOUT):
    return srcmod.http_post_json(TWITCH_GQL, body, {"Client-ID": TWITCH_CLIENT_ID}, timeout=timeout)


def _twitch_page(video_id: str, offset: float) -> dict:
    """One comments page starting at (or slightly before) `offset`. Raw query first (survives hash rotation),
    persisted query as a second try."""
    off = int(max(0, offset or 0))
    try:
        d = _twitch_post({"query": TWITCH_COMMENTS_QUERY, "variables": {"id": str(video_id), "off": off}})
        comments = ((d.get("data") or {}).get("video") or {}).get("comments")
        if comments is not None:
            return comments
    except urllib.error.HTTPError:
        pass
    d = _twitch_post([{"operationName": "VideoCommentsByOffsetOrCursor",
                       "variables": {"videoID": str(video_id), "contentOffsetSeconds": off},
                       "extensions": {"persistedQuery": {"version": 1, "sha256Hash": TWITCH_COMMENTS_HASH}}}])
    d = d[0] if isinstance(d, list) else d
    video = (d.get("data") or {}).get("video")
    if not video:
        raise ChatUnavailable("twitch returned no video (deleted, sub-only or private)")
    if video.get("comments") is None:
        raise ChatUnavailable("twitch refused the comments request (integrity check)")
    return video["comments"]


def _twitch_slice(video_id, s, e, check, progress) -> list:
    rows, seen = [], set()
    pos = float(s)
    empties = 0
    while pos < e:
        page = _retry(lambda: _twitch_page(video_id, pos), check=check)
        edges = page.get("edges") or []
        last_off = pos
        for ed in edges:
            n = ed.get("node") or {}
            nid, off = n.get("id"), n.get("contentOffsetSeconds")
            if off is None:
                continue
            last_off = max(last_off, float(off))
            if nid in seen:
                continue
            seen.add(nid)
            if s <= off < e:
                user = ((n.get("commenter") or {}).get("login")) or "anon"
                text = "".join(f.get("text") or "" for f in ((n.get("message") or {}).get("fragments") or [])).strip()
                if text:
                    rows.append((float(off), user, text))
        if not edges:
            empties += 1
            pos += 60.0           # silence (or past the end): hop ahead
            if empties >= 20:
                break
        else:
            empties = 0
            pos = last_off if last_off > pos else pos + 1.0
        progress(min(1.0, (pos - s) / max(e - s, 1.0)))
    return rows


def twitch_replay(video_id: str, start: float, end: float, check=lambda: None, progress=lambda f: None,
                  workers: int = 4) -> list[Msg]:
    # probe first so a dead video fails fast with a clear reason
    try:
        _retry(lambda: _twitch_page(video_id, start), tries=2, check=check)
    except ChatUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        raise ChatUnavailable(f"twitch comments request failed: {e}") from e
    sl = _slices(start, end, workers)
    done = [0.0] * len(sl)
    lock = threading.Lock()

    def one(i):
        def prog(f):
            with lock:
                done[i] = f
                progress(sum(done) / len(done))
        return _twitch_slice(video_id, sl[i][0], sl[i][1], check, prog)
    with ThreadPoolExecutor(max_workers=len(sl)) as ex:
        parts = list(ex.map(one, range(len(sl))))
    return _dedupe_sort([r for p in parts for r in p])


# ---------------------------------------------------------------------------------------------- YouTube
YT_REPLAY_URL = "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat_replay?key={key}&prettyPrint=false"


def _yt_resolve(video_id: str) -> dict:
    from . import ytchat
    html = srcmod.http_get(f"https://www.youtube.com/watch?v={video_id}", srcmod.YT_HEADERS, timeout=25)
    data, _player = srcmod.yt_initial(html)
    key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
    ver = re.search(r'"INNERTUBE_CONTEXT_CLIENT_VERSION":"([^"]+)"', html) or re.search(r'"clientVersion":"([^"]+)"', html)
    renders = ytchat._find_all(data, "liveChatRenderer", [])
    if not renders:
        raise ChatUnavailable("youtube: this video has no chat replay (chat off, never a live stream or replay removed)")
    if not (key and ver):
        raise ChatUnavailable("youtube: could not read the InnerTube key from the watch page")
    lc = renders[0]
    tok = None
    for c in lc.get("continuations", []):
        tok = ytchat._cont_token(c) or tok
    if not tok:
        raise ChatUnavailable("youtube: no chat replay continuation on the watch page")
    return {"key": key.group(1), "version": ver.group(1), "token": tok}


def _yt_post(info: dict, video_id: str, cont: str, offset_ms: int) -> dict:
    body = {"context": {"client": {"clientName": "WEB", "clientVersion": info["version"], "hl": "en", "gl": "US"}},
            "continuation": cont, "currentPlayerState": {"playerOffsetMs": str(int(offset_ms))}}
    return srcmod.http_post_json(YT_REPLAY_URL.format(key=info["key"]), body,
                                 {"Origin": "https://www.youtube.com",
                                  "Referer": f"https://www.youtube.com/watch?v={video_id}", **srcmod.YT_HEADERS},
                                 timeout=REQ_TIMEOUT)


def yt_parse_replay_actions(actions: list) -> list[tuple[str, float, str, str]]:
    """replayChatItemAction list -> [(id, offset_seconds, user, text)]. Paid messages count as chat."""
    from .ytchat import parse_runs
    out = []
    for a in actions or []:
        r = a.get("replayChatItemAction")
        if not r:
            continue
        try:
            off = int(r.get("videoOffsetTimeMsec", 0)) / 1000.0
        except (TypeError, ValueError):
            continue
        for x in r.get("actions", []):
            item = (x.get("addChatItemAction") or {}).get("item") or {}
            for kind in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer"):
                rr = item.get(kind)
                if not rr:
                    continue
                text = parse_runs(rr.get("message") or {})
                if not text and kind == "liveChatPaidMessageRenderer":
                    text = "superchat"
                if not text:
                    continue
                user = (rr.get("authorName") or {}).get("simpleText", "") or "anon"
                out.append((rr.get("id", ""), off, user, text))
    return out


def _yt_slice(info, video_id, s, e, check, progress) -> list:
    rows, seen = [], set()
    cont = info["token"]
    pos = float(s)
    stalls = 0
    while True:
        d = _retry(lambda: _yt_post(info, video_id, cont, int(pos * 1000)), check=check)
        lcc = (d.get("continuationContents") or {}).get("liveChatContinuation") or {}
        got = yt_parse_replay_actions(lcc.get("actions"))
        top = pos
        for mid, off, user, text in got:
            top = max(top, off)
            if mid in seen:
                continue
            seen.add(mid)
            if s <= off < e:
                rows.append((off, user, text))
        nxt = None
        for c in lcc.get("continuations", []):
            for k in ("liveChatReplayContinuationData", "playerSeekContinuationData"):
                if isinstance(c.get(k), dict) and c[k].get("continuation"):
                    nxt = c[k]["continuation"]
                    break
        progress(min(1.0, (top - s) / max(e - s, 1.0)))
        stalls = stalls + 1 if top <= pos + 0.001 else 0
        pos = max(pos, top)
        if not nxt or pos >= e or stalls >= 3:
            break
        cont = nxt
    return rows


def youtube_replay(video_id: str, start: float, end: float, check=lambda: None, progress=lambda f: None,
                   workers: int = 3) -> list[Msg]:
    info = _retry(lambda: _yt_resolve(video_id), tries=2, check=check)
    # probe: a seek at `start` must answer with a chat continuation
    try:
        d = _retry(lambda: _yt_post(info, video_id, info["token"], int(start * 1000)), tries=2, check=check)
    except Exception as e:  # noqa: BLE001
        raise ChatUnavailable(f"youtube replay request failed: {e}") from e
    if not (d.get("continuationContents") or {}).get("liveChatContinuation"):
        raise ChatUnavailable("youtube: replay endpoint answered without a chat continuation")
    sl = _slices(start, end, workers, min_len=1200.0)
    done = [0.0] * len(sl)
    lock = threading.Lock()

    def one(i):
        def prog(f):
            with lock:
                done[i] = f
                progress(sum(done) / len(done))
        return _yt_slice(info, video_id, sl[i][0], sl[i][1], check, prog)
    with ThreadPoolExecutor(max_workers=len(sl)) as ex:
        parts = list(ex.map(one, range(len(sl))))
    return _dedupe_sort([r for p in parts for r in p])


# ---------------------------------------------------------------------------------------------- Kick
KICK_WINDOW = 5.0     # the history endpoint returns the messages of a 5 s window starting at start_time


def _kick_window(channel_id, t0: datetime) -> list:
    url = (f"https://kick.com/api/v2/channels/{channel_id}/messages?start_time="
           f"{t0.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')}")
    d = json.loads(srcmod.http_get(url, {"Accept": "application/json"}, timeout=REQ_TIMEOUT))
    return ((d.get("data") or {}).get("messages")) or []


def kick_replay(channel_id, air_start: datetime, start: float, end: float, check=lambda: None,
                progress=lambda f: None, workers: int = 8) -> list[Msg]:
    """air_start = wall time of video t=0 (the livestream's start_time)."""
    from .kickchat import clean_content
    wins = int((end - start) // KICK_WINDOW) + 1
    try:
        _retry(lambda: _kick_window(channel_id, air_start + timedelta(seconds=start)), tries=2, check=check)
    except Exception as e:  # noqa: BLE001
        raise ChatUnavailable(f"kick chat history request failed: {e}") from e
    done = [0]
    lock = threading.Lock()
    truncated = [0]
    fails = [0]

    def one(i):
        check()
        t0 = air_start + timedelta(seconds=start + i * KICK_WINDOW)
        try:
            ms = _retry(lambda: _kick_window(channel_id, t0), tries=3, check=check)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001
            with lock:
                fails[0] += 1
            ms = []
        with lock:
            done[0] += 1
            if len(ms) >= 45:
                truncated[0] += 1
            if done[0] % 20 == 0:
                progress(done[0] / wins)
        rows = []
        for m in ms:
            if m.get("type") not in (None, "message", "reply"):
                continue
            text = clean_content(m.get("content", ""))
            if not text:
                continue
            try:
                ts = datetime.fromisoformat(m["created_at"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            off = (ts - air_start).total_seconds()
            if start <= off < end:
                rows.append((off, (m.get("sender") or {}).get("username") or "anon", text))
        return rows
    with ThreadPoolExecutor(max_workers=workers) as ex:
        parts = list(ex.map(one, range(wins)))
    if fails[0] > wins * 0.3:
        raise ChatUnavailable(f"kick chat history failed for {fails[0]} of {wins} windows (rate limited?)")
    if truncated[0]:
        log.info("kick chat: %d windows returned a full page (counts there are a lower bound)", truncated[0])
    seen, rows = set(), []
    for p in parts:
        for r in p:
            k = (r[0], r[1], r[2])
            if k not in seen:
                seen.add(k)
                rows.append(r)
    return _dedupe_sort(rows)


# ---------------------------------------------------------------------------------------------- facade
def fetch(meta: dict, start: float, end: float, check=lambda: None, progress=lambda f: None) -> list[Msg]:
    """Dispatch on meta["platform"]. Raises ChatUnavailable (readable reason) or Cancelled."""
    plat = meta["platform"]
    if plat == "twitch":
        return twitch_replay(meta["vid"], start, end, check, progress)
    if plat == "youtube":
        return youtube_replay(meta["vid"], start, end, check, progress)
    if plat == "kick":
        if not meta.get("air_start") or not meta.get("channel_id"):
            raise ChatUnavailable("kick: video start time or channel id unknown")
        air = datetime.fromtimestamp(meta["air_start"], tz=timezone.utc)
        return kick_replay(meta["channel_id"], air, start, end, check, progress)
    raise ChatUnavailable(f"no chat replay reader for {plat}")


def save(msgs: list[Msg], path: Path):
    with open(path, "w", encoding="utf-8") as f:
        for t, u, x in msgs:
            f.write(json.dumps({"t": t, "u": u, "m": x}, ensure_ascii=False) + "\n")


def load(path: Path) -> list[Msg]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                out.append((float(d["t"]), d["u"], d["m"]))
            except (ValueError, KeyError):
                continue
    return out
