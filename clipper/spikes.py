"""Moment detection: chat spikes over fixed wall-clock buckets, audio triggers, and a 0-10 pre-score."""
from __future__ import annotations

import collections
import logging
import statistics
import threading
import time
from typing import Callable

# One table: (category tokens, hook). First match wins ties; highest message weight wins otherwise.
LAUGH_EMOJI = "😂💀🤣"
HOOK_TABLE: list[tuple[frozenset, str]] = [
    (frozenset({"KEKW", "LUL", "OMEGALUL", "LMAO", "LOL", "ICANT", "KEKL", "LULW", "LMFAO"}), "had chat crying"),
    (frozenset({"W", "WW", "WWW", "BIGW"}), "W moment"),
    (frozenset({"L", "LL", "LLL", "BIGL"}), "took the L"),
    (frozenset({"?", "WHAT", "HUH", "WTF", "WHAT?"}), "what just happened"),
    (frozenset({"CLIP", "CLIPIT", "CLIP_IT"}), "chat said CLIP IT"),
    (frozenset({"POG", "POGGERS", "POGU", "POGCHAMP", "POGGIES", "POGSLIDE"}), "insane moment"),
]
DEFAULT_HOOK = "chat went crazy"
MIN_WEIGHT = 3     # ...and at least this many messages
MIN_SHARE = 0.12  # a hook category must account for at least this share of counted messages


def _category(tok: str) -> int | None:
    t = tok.upper().strip(".,!;:\"'()")
    if t and set(t) <= {"?"}:
        t = "?"
    if any(ch in tok for ch in LAUGH_EMOJI):
        return 0
    for i, (names, _) in enumerate(HOOK_TABLE):
        if t in names:
            return i
    return None


def pick_hook(token_counts: dict, n_msgs: int) -> str:
    weights: dict[int, int] = {}
    for tok, c in token_counts.items():
        cat = _category(tok)
        if cat is not None:
            weights[cat] = weights.get(cat, 0) + c
    if not weights or n_msgs <= 0:
        return DEFAULT_HOOK
    best = min(weights, key=lambda k: (-weights[k], k))
    return HOOK_TABLE[best][1] if weights[best] >= max(MIN_WEIGHT, MIN_SHARE * n_msgs) else DEFAULT_HOOK


REACTION_GROUPS = {"laugh": {0}, "shock": {3}, "hype": {1, 5}, "clip": {4}}  # indexes into HOOK_TABLE


def reaction_mix(token_counts: dict, n_msgs: int) -> dict:
    """Share of counted messages that carry a laugh / shock / hype / clip reaction token."""
    if n_msgs <= 0:
        return {k: 0.0 for k in REACTION_GROUPS}
    tot = {k: 0 for k in REACTION_GROUPS}
    for tok, c in token_counts.items():
        cat = _category(tok)
        for g, idx in REACTION_GROUPS.items():
            if cat in idx:
                tot[g] += c
    return {g: round(min(1.0, v / n_msgs), 3) for g, v in tot.items()}


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def pre_score(spike: dict, audio_z: float | None, audio_boost: float = 1.5) -> float:
    """Heuristic 0-10 score, used when the AI pass is off or fails.
    chat strength (0-2.5) + chat uniqueness (0-1) + reaction mix (0-2) + audio (0-2) + base 2."""
    az = audio_z or 0.0
    if spike.get("source") in ("audio", "sound"):
        return round(max(1.0, min(10.0, 2.0 + _clamp01((az - 3.0) / 5.0) * 5.0)), 1)
    s = 2.0
    s += _clamp01((spike.get("chat_z", 0.0) - 3.0) / 5.0) * 2.5
    s += _clamp01((spike.get("unique_ratio", 0.0) - 0.5) / 0.5) * 1.0
    mix = spike.get("mix") or {}
    s += _clamp01(sum(mix.values()) / 0.35) * 2.0
    if az >= audio_boost:
        s += _clamp01((az - audio_boost) / 3.0) * 2.0
    if spike.get("superchats"):
        s += 0.3
    return round(max(1.0, min(10.0, s)), 1)


class Detector:
    """Chat spike detector (5 s buckets by default) plus audio triggers for no-chat / chat-down streams."""

    def __init__(self, channel: str, cfg, on_spike: Callable[[dict], None] | None = None,
                 on_bucket: Callable[[dict], None] | None = None, chat_enabled: bool = True):
        self.channel = channel
        self.c = cfg  # detect section
        self.on_spike = on_spike
        self.on_bucket = on_bucket
        self.chat_enabled = chat_enabled
        self.log = logging.getLogger(f"clipper.{channel}")
        self.ignore = {u.lower() for u in getattr(cfg, "ignore_users", [])}
        self.min_unique_ratio = float(getattr(cfg, "min_unique_ratio", 0.0))
        self.lock = threading.Lock()
        self.cur: int | None = None
        self.users: collections.Counter = collections.Counter()
        self.texts: list[str] = []
        self.supers = 0
        self.history: collections.deque = collections.deque(maxlen=cfg.baseline_buckets)
        self.closed: collections.deque = collections.deque(maxlen=max(120, int(600 / cfg.bucket_seconds)))
        self.last_spike_ts = -1e18
        self.last_msg_wall = 0.0
        self._stop = threading.Event()

    # --- feeding -------------------------------------------------------
    def feed(self, ts: float, user: str, text: str, superchat: bool = False):
        u = user.lower()
        if u in self.ignore or text.lstrip().startswith("!"):
            return
        with self.lock:
            self._advance(ts)
            self.last_msg_wall = max(self.last_msg_wall, ts)
            if superchat:
                self.supers += 1
            if self.users[u] >= self.c.per_user_cap:
                return
            self.users[u] += 1
            self.texts.append(text)

    def tick(self, now: float | None = None):
        with self.lock:
            self._advance(now if now is not None else time.time())

    def start_ticker(self):
        threading.Thread(target=self._tick_loop, daemon=True, name=f"tick-{self.channel}").start()

    def stop(self):
        self._stop.set()

    def _tick_loop(self):
        while not self._stop.wait(1.0):
            self.tick()

    def chat_alive(self) -> bool:
        return self.chat_enabled and time.time() - self.last_msg_wall < 120

    def buckets_between(self, wall_a: float, wall_b: float) -> list[dict]:
        with self.lock:
            return [b for b in self.closed if b["end"] > wall_a and b["start"] < wall_b]

    # --- audio ---------------------------------------------------------
    def discovery_trigger(self, wall_ts: float) -> bool:
        """Calm stream: fire a 'first look' moment if nothing fired for discovery_minutes."""
        mins = float(getattr(self.c, "discovery_minutes", 0) or 0)
        if mins <= 0:
            return False
        with self.lock:
            if wall_ts - self.last_spike_ts < mins * 60:
                return False
            self.last_spike_ts = wall_ts
        spike = {"channel": self.channel, "wall_ts": wall_ts, "source": "discovery", "count": 0, "users": 0,
                 "unique_ratio": 0.0, "baseline_mean": 0.0, "chat_z": 0.0, "top_tokens": [], "samples": [],
                 "superchats": 0, "hook": "first look", "mix": {}, "audio_z": None}
        self.log.info("DISCOVERY sample (no moment for %.0f min)", mins)
        if self.on_spike:
            try:
                self.on_spike(spike)
            except Exception:
                self.log.exception("on_spike failed")
        return True

    def audio_trigger(self, wall_ts: float, z: float):
        """Sustained loud audio. Only fires a spike when chat cannot (no chat reader, or chat is silent/down)."""
        if self.chat_alive():
            return
        with self.lock:
            if wall_ts - self.last_spike_ts < self.c.cooldown_seconds:
                return
            self.last_spike_ts = wall_ts
        spike = {"channel": self.channel, "wall_ts": wall_ts, "source": "audio", "count": 0, "users": 0,
                 "unique_ratio": 0.0, "baseline_mean": 0.0, "chat_z": 0.0, "top_tokens": [], "samples": [],
                 "superchats": 0, "hook": DEFAULT_HOOK, "mix": {}, "audio_z": round(z, 2)}
        self.log.info("SPIKE (audio) z=%.1f", z)
        if self.on_spike:
            try:
                self.on_spike(spike)
            except Exception:
                self.log.exception("on_spike failed")

    def sound_trigger(self, wall_ts: float, z: float, kind: str = "laughter"):
        """A laughter, scream or cheer far above this stream's own baseline (clipper.brain.SoundMonitor). Fires even while
        chat is alive, shares the cooldown with chat and loudness spikes so one moment is one candidate."""
        with self.lock:
            if wall_ts - self.last_spike_ts < self.c.cooldown_seconds:
                return
            self.last_spike_ts = wall_ts
        spike = {"channel": self.channel, "wall_ts": wall_ts, "source": "sound", "count": 0, "users": 0,
                 "unique_ratio": 0.0, "baseline_mean": 0.0, "chat_z": 0.0, "top_tokens": [], "samples": [],
                 "superchats": 0, "hook": DEFAULT_HOOK, "mix": {}, "audio_z": round(z, 2), "why": [kind]}
        self.log.info("SPIKE (sound: %s) z=%.1f", kind, z)
        if self.on_spike:
            try:
                self.on_spike(spike)
            except Exception:
                self.log.exception("on_spike failed")

    # --- internals -----------------------------------------------------
    def _advance(self, ts: float):
        idx = int(ts // self.c.bucket_seconds)
        if self.cur is None:
            self.cur = idx
            return
        if idx <= self.cur:
            return
        if idx - self.cur > 2 * self.c.baseline_buckets:  # machine slept / long gap
            self._close(self.cur)
            self.history.clear()
            self.cur = idx
            return
        while self.cur < idx:
            self._close(self.cur)
            self.cur += 1

    def _close(self, idx: int):
        count = len(self.texts)
        tokens: collections.Counter = collections.Counter()
        for t in self.texts:
            for tok in set(t.split()):  # each token once per message
                tokens[tok] += 1
        texts = self.texts
        n_msgs = count
        n_users = len(self.users)
        supers = self.supers
        self.users = collections.Counter()
        self.texts = []
        self.supers = 0
        start = idx * self.c.bucket_seconds
        end = (idx + 1) * self.c.bucket_seconds
        hist = list(self.history)
        warmed = len(hist) >= self.c.warmup_buckets
        mean = statistics.fmean(hist) if hist else 0.0
        std = statistics.pstdev(hist) if len(hist) > 1 else 0.0
        med = statistics.median(hist) if hist else 0.0
        ratio_u = (n_users / count) if count else 0.0
        cooldown_ok = end - self.last_spike_ts >= self.c.cooldown_seconds
        checks = {
            "warmed": warmed,
            "min_messages": count >= self.c.min_messages,
            "sigma": count >= mean + self.c.sigma * std,
            "ratio": count >= self.c.ratio * med,
            "unique": ratio_u >= self.min_unique_ratio,
            "cooldown": cooldown_ok,
        }
        is_spike = all(checks.values())
        self.history.append(count)
        top = tokens.most_common(8)
        rec = {"start": start, "end": end, "count": count, "users": n_users, "top": top[:6],
               "samples": texts[:25], "supers": supers}
        self.closed.append(rec)
        info = {"bucket_end": end, "count": count, "users": n_users, "unique_ratio": round(ratio_u, 2),
                "mean": mean, "std": std, "median": med, "warmed": warmed, "checks": checks,
                "is_spike": is_spike, "top": top, "samples": texts[:25], "supers": supers}
        if self.on_bucket:
            try:
                self.on_bucket(info)
            except Exception:
                self.log.exception("on_bucket failed")
        if is_spike:
            self.last_spike_ts = end
            spike = {"channel": self.channel, "wall_ts": end, "source": "chat", "count": count,
                     "users": n_users, "unique_ratio": round(ratio_u, 2), "baseline_mean": round(mean, 2),
                     "chat_z": round((count - mean) / max(std, 1.0), 2), "top_tokens": top,
                     "samples": texts[:25], "superchats": supers, "hook": pick_hook(tokens, n_msgs),
                     "mix": reaction_mix(tokens, n_msgs), "audio_z": None}
            self.log.info("SPIKE count=%d users=%d baseline=%.1f z=%.1f hook=%r top=%s", count, n_users, mean,
                          spike["chat_z"], spike["hook"], top[:4])
            if self.on_spike:
                try:
                    self.on_spike(spike)
                except Exception:
                    self.log.exception("on_spike failed")
