"""Stream sources: URL parsing, live metadata (game / title / display name), SEO keyword matching."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from . import niches
from .config import find_bin
from .platform_utils import popen_kwargs

DESKTOP_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")
log = logging.getLogger("clipper.sources")


@dataclass
class Source:
    platform: str          # twitch | youtube | kick | <other site name>
    handle: str
    key: str               # f"{platform}-{handle}" lowercased, filesystem safe
    url: str               # canonical channel link (used in the credit line)
    record_url: str        # what streamlink records
    chat_kind: str         # twitch | youtube | kick | none
    name_hint: str | None = None   # display name from the [names] table
    star: bool = False             # a top streamer: ranked first, notified loudly
    yt_channel: str = "main"       # which of our YouTube channels this streamer's clips go to
    lang: str = "en"               # spoken language ("hi" = Hindi/Hinglish): whisper model + AI prompt
    niche: str = ""                # niche pack id (gaming, podcast, ...); "" = auto: by stream category, else the default
    detect_overrides: dict = field(default_factory=dict)   # per-stream [detect] values, e.g. min_messages

    @property
    def chat_enabled(self) -> bool:
        return self.chat_kind != "none"


@dataclass
class StreamInfo:
    """Live metadata for one stream, shared between the poller, the cutter and the CLI."""
    display_name: str = ""
    game: str = ""
    title: str = ""
    live: bool = False
    updated: float = 0.0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"display_name": self.display_name, "game": self.game, "stream_title": self.title,
                "live": self.live, "updated": self.updated}


def _safe(s: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", s.lower()).strip("_.-") or "stream"


def _norm(u: str) -> str:
    return re.sub(r"^https?://(www\.|m\.)?", "", u.strip().lower()).rstrip("/")


def lookup_name(names: dict, src_url: str, handle: str, key: str) -> str | None:
    wanted = {_norm(src_url), handle.lower().lstrip("@"), key.lower()}
    for k, v in (names or {}).items():
        if _norm(str(k)).lstrip("@") in wanted or _norm(str(k)) in wanted:
            return str(v)
    return None


def parse_source(raw: str, names: dict | None = None) -> Source:
    raw = raw.strip()
    if not re.match(r"^[a-z]+://", raw, re.I):
        # bare handle -> twitch (legacy `channels = [...]`), bare domain/path -> https
        raw = f"https://www.twitch.tv/{raw.lstrip('#@')}" if re.fullmatch(r"[A-Za-z0-9_]{2,25}", raw.lstrip("#@")) \
            else "https://" + raw
    u = urlparse(raw)
    host = (u.hostname or "").lower()
    host = re.sub(r"^(www\.|m\.|music\.|gaming\.)", "", host)
    parts = [p for p in u.path.split("/") if p]
    if host.endswith("twitch.tv"):
        if not parts:
            raise ValueError(f"no twitch channel in {raw}")
        h = parts[0].lower()
        src = Source("twitch", h, f"twitch-{_safe(h)}", f"https://www.twitch.tv/{h}",
                     f"https://www.twitch.tv/{h}", "twitch")
    elif host.endswith("kick.com"):
        if not parts:
            raise ValueError(f"no kick channel in {raw}")
        h = parts[0].lower()
        src = Source("kick", h, f"kick-{_safe(h)}", f"https://kick.com/{h}", f"https://kick.com/{h}", "kick")
    elif host.endswith("youtube.com") or host == "youtu.be":
        qs = parse_qs(u.query)
        if host == "youtu.be" and parts:
            vid = parts[0]
        elif parts and parts[0] in ("watch",) and "v" in qs:
            vid = qs["v"][0]
        elif len(parts) >= 2 and parts[0] in ("live", "shorts", "embed"):
            vid = parts[1]
        else:
            vid = ""
        if vid:
            wurl = f"https://www.youtube.com/watch?v={vid}"
            src = Source("youtube", vid, f"youtube-{_safe(vid)}", wurl, wurl, "youtube")
        elif parts and parts[0].startswith("@"):
            h = parts[0]
            base = f"https://www.youtube.com/{h}"
            src = Source("youtube", h.lstrip("@"), f"youtube-{_safe(h.lstrip('@'))}", base, f"{base}/live", "youtube")
        elif len(parts) >= 2 and parts[0] in ("channel", "c", "user"):
            h = parts[1]
            base = f"https://www.youtube.com/{parts[0]}/{h}"
            src = Source("youtube", h, f"youtube-{_safe(h)}", base, f"{base}/live", "youtube")
        else:
            raise ValueError(f"cannot find a YouTube channel or video in {raw}")
    else:
        site = host.split(".")
        site = site[-2] if len(site) >= 2 else (site[0] if site else "site")
        handle = next((p.lstrip("@") for p in reversed(parts) if p.lower() not in ("live", "stream", "video", "videos")),
                      host)
        src = Source(_safe(site), handle, f"{_safe(site)}-{_safe(handle)}", raw, raw, "none")
    src.name_hint = lookup_name(names or {}, raw, src.handle, src.key) or lookup_name(names or {}, src.url, src.handle, src.key)
    return src


def parse_all(cfg) -> list[Source]:
    out, seen = [], set()
    for u in cfg.streams:
        s = parse_source(u, cfg.names)
        opts = getattr(cfg, "stream_opts", {}).get(u, {})
        s.lang = str(opts.get("lang", "en")).lower()
        s.star = bool(opts.get("star", False))
        s.niche = niches.clean_id(opts.get("niche"))
        chans = getattr(cfg, "yt_channels", [])
        s.yt_channel = str(opts.get("channel") or next((c["name"] for c in chans if s.lang in c["langs"]), "main"))
        s.detect_overrides = {k: opts[k] for k in ("min_messages", "sigma", "ratio", "min_unique_ratio",
                                                   "cooldown_seconds", "audio_sigma") if k in opts}
        if s.key in seen:
            continue
        seen.add(s.key)
        out.append(s)
    return out


def with_stream_opts(cfg, src: Source) -> Source:
    """Copy lang / niche / detect overrides from the config entry with the same key (for sources parsed from a CLI URL)."""
    if src.lang == "en" and not src.detect_overrides and not src.niche:
        for s in parse_all(cfg):
            if s.key == src.key:
                src.lang, src.detect_overrides, src.star = s.lang, dict(s.detect_overrides), s.star
                src.niche = s.niche
                src.yt_channel = s.yt_channel
                src.name_hint = src.name_hint or s.name_hint
                break
    return src


def detect_cfg(cfg, src: Source):
    """The [detect] section with this stream's overrides applied."""
    from .config import Section
    if not src.detect_overrides:
        return cfg.detect
    d = cfg.detect.as_dict()
    d.update(src.detect_overrides)
    return Section(d)


# ---------------------------------------------------------------------- HTTP helpers
def http_get(url: str, headers: dict | None = None, timeout: float = 20) -> str:
    h = {"User-Agent": DESKTOP_UA, "Accept-Language": "en-US,en;q=0.9"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def http_post_json(url: str, body: dict, headers: dict | None = None, timeout: float = 20) -> dict:
    h = {"User-Agent": DESKTOP_UA, "Content-Type": "application/json", "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


YT_HEADERS = {"Cookie": "CONSENT=YES+1; SOCS=CAI"}


def kick_channel(slug: str) -> dict:
    return json.loads(http_get(f"https://kick.com/api/v2/channels/{slug}", {"Accept": "application/json"}))


def yt_initial(html: str) -> tuple[dict, dict]:
    """(ytInitialData, ytInitialPlayerResponse) parsed out of a watch / live page."""
    dec = json.JSONDecoder()
    out = []
    for marker in ("ytInitialData", "ytInitialPlayerResponse"):
        d = {}
        m = re.search(marker + r"\s*=\s*\{", html)
        if m:
            try:
                d, _ = dec.raw_decode(html[m.end() - 1:])
            except ValueError:
                d = {}
        out.append(d)
    return out[0], out[1]


# ---------------------------------------------------------------------- metadata
def _streamlink_meta(src: Source) -> dict:
    sl = find_bin("streamlink")
    if not sl:
        return {}
    try:
        r = subprocess.run([sl, "--json", src.record_url], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, **popen_kwargs(low=False))
        data = json.loads(r.stdout or "{}")
    except Exception as e:
        log.debug("streamlink --json failed for %s: %s", src.key, e)
        return {}
    meta = data.get("metadata") or {}
    return {"live": bool(data.get("streams")) and "error" not in data,
            "display_name": meta.get("author") or "", "game": meta.get("category") or "",
            "title": meta.get("title") or ""}


def fetch_meta(src: Source) -> dict:
    """Return {live, display_name, game, title}. Never raises; empty strings when unknown."""
    out = {"live": False, "display_name": "", "game": "", "title": ""}
    try:
        if src.platform == "kick":
            d = kick_channel(src.handle)
            ls = d.get("livestream") or {}
            cats = ls.get("categories") or []
            out.update(live=bool(ls.get("is_live", bool(ls))), display_name=(d.get("user") or {}).get("username") or "",
                       game=(cats[0].get("name") if cats else "") or "", title=ls.get("session_title") or "")
        elif src.platform == "youtube":
            html = http_get(src.record_url, YT_HEADERS)
            data, player = yt_initial(html)
            vd = player.get("videoDetails") or {}
            live = bool(vd.get("isLive")) or bool((player.get("microformat", {}).get("playerMicroformatRenderer", {})
                                                    .get("liveBroadcastDetails") or {}).get("isLiveNow"))
            out.update(live=live, display_name=vd.get("author") or "", title=vd.get("title") or "")
            out["extra"] = {"video_id": vd.get("videoId", "")}
        else:
            m = _streamlink_meta(src)
            out.update({k: v for k, v in m.items() if v or k == "live"})
    except Exception as e:
        log.debug("metadata fetch failed for %s: %s", src.key, e)
        if src.platform in ("kick", "youtube"):
            m = _streamlink_meta(src)
            out.update({k: v for k, v in m.items() if v or k == "live"})
    return out


def derive_display_name(src: Source, meta_name: str = "") -> str:
    if src.name_hint:
        return src.name_hint
    if meta_name:
        return meta_name
    h = src.handle
    if src.platform == "youtube" and (h.startswith("UC") and len(h) > 20 or len(h) == 11):
        return h
    return h[:1].upper() + h[1:]


def apply_meta(info: StreamInfo, src: Source, meta: dict):
    info.live = bool(meta.get("live"))
    info.display_name = derive_display_name(src, meta.get("display_name") or "")
    if meta.get("game") or info.live:
        info.game = meta.get("game") or ""
    if meta.get("title") or info.live:
        info.title = meta.get("title") or ""
    info.updated = time.time()
    if meta.get("extra"):
        info.extra.update(meta["extra"])


def new_info(src: Source) -> StreamInfo:
    return StreamInfo(display_name=derive_display_name(src))


class MetaPoller(threading.Thread):
    """Polls live metadata every `interval` seconds while the recorder has a live session."""

    def __init__(self, src: Source, info: StreamInfo, recorder, stop: threading.Event, interval: float = 180.0):
        super().__init__(daemon=True, name=f"meta-{src.key}")
        self.src, self.info, self.recorder, self.stop_evt, self.interval = src, info, recorder, stop, interval
        self.log = logging.getLogger(f"clipper.{src.key}")

    def run(self):
        last_sess = None
        last = 0.0
        while not self.stop_evt.wait(2):
            sess = self.recorder.current_session()
            if not sess:
                last_sess = None
                continue
            if sess is not last_sess or time.time() - last >= self.interval:
                last_sess, last = sess, time.time()
                apply_meta(self.info, self.src, fetch_meta(self.src))
                self.recorder.apply_info_to_session(sess)
                self.log.info("meta: name=%r game=%r title=%r", self.info.display_name, self.info.game,
                              self.info.title[:70])


# ---------------------------------------------------------------------- SEO keyword
def seo_match(cfg, game: str, title: str, niche=None) -> dict | None:
    """Mandatory title keyword + base hashtags/tags for a stream, or None. The user's [[seo.games]] entries first,
    then the niche packs' [seo] sections (see niches.seo_for)."""
    return niches.seo_for(cfg, game, title, niche)
