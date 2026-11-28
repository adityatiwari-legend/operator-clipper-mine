"""The live set of watched streams: start, stop and change streams while `clipper watch` keeps running.

Each stream owns a recorder, a chat reader, a spike detector and a metadata poller, all tied to one per-stream stop
event. `StreamSet.apply(desired_sources)` diffs the wanted list against what runs and only touches what changed.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from .audio import AudioMonitor
from .chat import make_chat
from .recorder import Recorder
from .sources import MetaPoller, Source, derive_display_name, detect_cfg, new_info
from .spikes import Detector

log = logging.getLogger("clipper.streams")


def restart_sig(src: Source) -> tuple:
    """Everything that needs the stream's pieces restarted when it changes."""
    return (src.url, src.record_url, src.platform, src.lang, src.yt_channel, tuple(sorted(src.detect_overrides.items())))


def display_sig(src: Source) -> tuple:
    """Options that can change on the fly (read by the cutter / status at use time)."""
    return (src.name_hint, bool(src.star), src.niche)


def diff_sources(current: dict[str, Source], desired: list[Source]) -> dict:
    """Compare the running streams (key -> Source) with the wanted list.
    added: new sources; removed: keys to stop; restart: sources whose pieces must restart;
    inplace: sources with only a name / star / niche change; unchanged: keys."""
    want = {s.key: s for s in desired}
    out = {"added": [], "removed": [], "restart": [], "inplace": [], "unchanged": []}
    for key in current:
        if key not in want:
            out["removed"].append(key)
    for key, s in want.items():
        cur = current.get(key)
        if cur is None:
            out["added"].append(s)
        elif restart_sig(cur) != restart_sig(s):
            out["restart"].append(s)
        elif display_sig(cur) != display_sig(s):
            out["inplace"].append(s)
        else:
            out["unchanged"].append(key)
    return out


@dataclass
class Item:
    src: Source
    stop: threading.Event
    rec: Recorder
    det: Detector
    info: object
    poller: MetaPoller
    chat: object = None
    threads: list = field(default_factory=list)


class StreamSet:
    def __init__(self, cfg, cutter, recorders: dict, detectors: dict):
        self.cfg, self.cutter = cfg, cutter
        self.recorders, self.detectors = recorders, detectors   # shared with the Cutter
        self.sources: list[Source] = []                          # shared with the Reporter and discovery loop
        self.items: dict[str, Item] = {}
        self.global_stop = threading.Event()

    # ---------------------------------------------------------------- lifecycle of one stream
    def _spawn(self, src: Source, start: bool = True) -> Item:
        cfg = self.cfg
        stop = threading.Event()
        info = new_info(src)
        dcfg = detect_cfg(cfg, src)
        det = Detector(src.key, dcfg, on_spike=self.cutter.submit, chat_enabled=src.chat_enabled)

        def on_session(sess, det=det, dcfg=dcfg):
            if dcfg.audio:
                mon = AudioMonitor(sess, dcfg, det.audio_trigger)
                sess.audio = mon
                mon.start()
            if getattr(cfg.senses, "enabled", False) and getattr(cfg.senses, "live_sound", False):
                from .brain import SoundMonitor
                SoundMonitor(sess, cfg, det.sound_trigger).start()
        rec = Recorder(src, cfg, stop, info, on_session)
        poller = MetaPoller(src, info, rec, stop)
        chat = make_chat(src, lambda ts, u, t, sc=False, d=det: d.feed(ts, u, t, sc), stop, rec.chat_dir, cfg, info)
        if not chat:
            log.info("%s: no chat reader for %s, using audio-only detection", src.key, src.platform)
        item = Item(src, stop, rec, det, info, poller, chat)
        self.items[src.key] = item
        self.recorders[src.key] = rec
        self.detectors[src.key] = det
        self.sources.append(src)
        if start:
            det.start_ticker()
            rec.start()
            for t in (poller, chat):
                if t:
                    t.start()
        return item

    def _teardown(self, key: str, join_timeout: float = 15.0):
        """Stop one stream's pieces. The recorder ends its session cleanly (segment list closed, session marked
        ended); a cut already queued keeps its own references and finishes with what was recorded."""
        item = self.items.pop(key, None)
        if not item:
            return
        item.stop.set()
        item.det.stop()
        if item.chat is not None and getattr(item.chat, "sock", None):
            try:
                item.chat.sock.shutdown(2)
            except OSError:
                pass
        if item.rec.thread.is_alive():
            item.rec.thread.join(timeout=join_timeout)
        for t in (item.poller, item.chat):
            if t and t.is_alive():
                t.join(timeout=2)
        if self.recorders.get(key) is item.rec:
            self.recorders.pop(key, None)
        if self.detectors.get(key) is item.det:
            self.detectors.pop(key, None)
        self.sources[:] = [s for s in self.sources if s.key != key]

    # ---------------------------------------------------------------- the whole set
    def current(self) -> dict[str, Source]:
        return {k: i.src for k, i in self.items.items()}

    def apply(self, desired: list[Source]) -> dict:
        """Make the running set match `desired`. Returns the diff (for logging / tests)."""
        d = diff_sources(self.current(), desired)
        for key in d["removed"]:
            self._teardown(key)
            log.info("stream removed or disabled: %s (recording stopped, cut in progress will finish)", key)
        for s in d["restart"]:
            old = self.items[s.key].src
            self._teardown(s.key)
            self._spawn(s)
            log.info("stream options changed, restarted: %s (%s -> %s)", s.key, restart_sig(old)[3:], restart_sig(s)[3:])
        for s in d["inplace"]:
            item = self.items[s.key]
            item.src.name_hint, item.src.star, item.src.niche = s.name_hint, bool(s.star), s.niche
            if s.name_hint:
                item.info.display_name = derive_display_name(item.src, "")
            log.info("stream display options updated live: %s name=%r star=%s niche=%r", s.key, s.name_hint, s.star, s.niche)
        for s in d["added"]:
            self._spawn(s)
            log.info("stream added: %s [%s] %s", s.key, s.chat_kind, s.url)
        order = {s.key: n for n, s in enumerate(desired)}
        self.sources.sort(key=lambda s: order.get(s.key, 1e9))
        return d

    def stop_all(self):
        self.global_stop.set()
        for it in list(self.items.values()):
            it.stop.set()
            it.det.stop()
            if it.chat is not None and getattr(it.chat, "sock", None):
                try:
                    it.chat.sock.shutdown(2)
                except OSError:
                    pass

    def join_all(self, timeout: float = 40.0):
        for it in list(self.items.values()):
            if it.rec.thread.is_alive():
                it.rec.thread.join(timeout=timeout)
