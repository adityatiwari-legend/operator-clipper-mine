"""Anonymous YouTube live chat via InnerTube (no API key from the user, no Data API quota)."""
from __future__ import annotations

import re
import time

from .chat import BaseChat
from .sources import YT_HEADERS, http_get, http_post_json, yt_initial

POLL_URL = "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?key={key}&prettyPrint=false"


def _find_all(o, key, out):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                out.append(v)
            _find_all(v, key, out)
    elif isinstance(o, list):
        for v in o:
            _find_all(v, key, out)
    return out


def _cont_token(c: dict | None) -> str | None:
    """Continuation string from any of the continuation wrappers."""
    if not isinstance(c, dict):
        return None
    for k in ("reloadContinuationData", "invalidationContinuationData", "timedContinuationData",
              "liveChatReplayContinuationData"):
        if k in c and isinstance(c[k], dict) and c[k].get("continuation"):
            return c[k]["continuation"]
    return c.get("continuation") if isinstance(c.get("continuation"), str) else None


def parse_runs(msg: dict) -> str:
    """message.runs -> text, with emoji shortcuts (or the unicode emoji itself)."""
    if not isinstance(msg, dict):
        return ""
    if "simpleText" in msg:
        return msg["simpleText"]
    out = []
    for r in msg.get("runs", []):
        if "text" in r:
            out.append(r["text"])
        elif "emoji" in r:
            e = r["emoji"]
            eid = e.get("emojiId", "")
            if eid and "/" not in eid and len(eid) <= 8:  # standard unicode emoji
                out.append(eid)
            else:
                sc = (e.get("shortcuts") or [eid])[0]
                out.append(sc.strip(":") if sc else "")
    return "".join(out).strip()


def parse_actions(actions: list, now: float) -> list[tuple[float, str, str, bool, str]]:
    """-> [(ts, author, text, superchat, id)]"""
    out = []
    for a in actions or []:
        item = (a.get("addChatItemAction") or {}).get("item") or {}
        for kind in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer"):
            r = item.get(kind)
            if not r:
                continue
            author = (r.get("authorName") or {}).get("simpleText", "")
            text = parse_runs(r.get("message") or {})
            sc = kind == "liveChatPaidMessageRenderer"
            if sc and not text:
                text = "superchat"
            if not text:
                continue
            ts = now
            try:
                t = int(r.get("timestampUsec")) / 1e6
                if abs(now - t) < 180:
                    ts = t
            except (TypeError, ValueError):
                pass
            out.append((ts, author, text, sc, r.get("id", "")))
    return out


class YouTubeChat(BaseChat):
    def __init__(self, src, on_message, stop, chat_dir_fn=None):
        super().__init__(src.key, on_message, stop, chat_dir_fn)
        self.src = src
        self.video_id = ""

    # -- resolve the live video, API key and chat continuation from the page ----------------
    def resolve(self) -> dict | None:
        html = http_get(self.src.record_url, YT_HEADERS, timeout=25)
        data, player = yt_initial(html)
        vd = player.get("videoDetails") or {}
        key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
        ver = re.search(r'"INNERTUBE_CONTEXT_CLIENT_VERSION":"([^"]+)"', html) or \
            re.search(r'"clientVersion":"([^"]+)"', html)
        renders = _find_all(data, "liveChatRenderer", [])
        if not (key and ver and renders):
            return None
        lc = renders[0]
        if lc.get("isReplay") or not vd.get("isLive", True):
            return None
        conts = []
        for items in _find_all(lc, "subMenuItems", []):
            for it in items:  # "Top chat" vs "Live chat" (all messages): prefer all messages
                tok = _cont_token(it.get("continuation"))
                if tok:
                    conts.append((0 if "live" in (it.get("title", "").lower()) else 1, tok))
        main = None
        for c in lc.get("continuations", []):
            main = _cont_token(c) or main
        order = [t for _, t in sorted(conts)]
        if main:
            order.append(main)
        if not order:
            return None
        return {"key": key.group(1), "version": ver.group(1), "continuations": order,
                "video_id": vd.get("videoId", "")}

    def _poll(self, key, version, cont):
        body = {"context": {"client": {"clientName": "WEB", "clientVersion": version, "hl": "en", "gl": "US"}},
                "continuation": cont}
        return http_post_json(POLL_URL.format(key=key), body,
                              {"Origin": "https://www.youtube.com", "Referer": self.src.record_url, **YT_HEADERS},
                              timeout=20)

    def _session(self):
        info = self.resolve()
        if not info:
            self.log.info("youtube chat: no live chat found yet, retrying in 30s")
            self.stop_evt.wait(30)
            return
        self.video_id = info["video_id"]
        # try each candidate continuation until one answers with chat content
        data, cont = None, None
        for cand in info["continuations"]:
            try:
                d = self._poll(info["key"], info["version"], cand)
            except Exception as e:
                self.log.debug("continuation rejected: %s", e)
                continue
            if (d.get("continuationContents") or {}).get("liveChatContinuation"):
                data, cont = d, cand
                break
        if data is None:
            raise ConnectionError("no usable chat continuation")
        self.log.info("youtube chat connected (video %s)", self.video_id)
        seen: set[str] = set()
        last_msg = time.time()
        first = True   # the first poll returns a backlog; do not let it land in one bucket as a fake spike
        while not self.stop_evt.is_set():
            lcc = (data.get("continuationContents") or {}).get("liveChatContinuation")
            if not lcc:
                raise ConnectionError("chat continuation ended (stream over or restarted)")
            now = time.time()
            for ts, user, text, sc, mid in parse_actions(lcc.get("actions"), now):
                if mid and mid in seen:
                    continue
                if mid:
                    seen.add(mid)
                    if len(seen) > 5000:
                        seen.clear()
                last_msg = now
                if first and now - ts > 6:
                    continue
                self.emit(ts, user, text, sc)
            first = False
            nxt, delay = None, 1.5
            for c in lcc.get("continuations", []):
                nxt = _cont_token(c) or nxt
                for k in ("invalidationContinuationData", "timedContinuationData"):
                    if k in c and c[k].get("timeoutMs"):
                        delay = float(c[k]["timeoutMs"]) / 1000.0
            if not nxt:
                raise ConnectionError("no next continuation")
            if time.time() - last_msg > 600:
                raise ConnectionError("no chat for 10 min, re-resolving")
            if self.stop_evt.wait(min(max(delay, 0.6), 8.0)):
                return
            data = self._poll(info["key"], info["version"], nxt)
