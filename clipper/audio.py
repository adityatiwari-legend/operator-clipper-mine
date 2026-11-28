"""Per-second loudness of the recorded segments, rolling baseline, z-scores and sustained-loud triggers."""
from __future__ import annotations

import logging
import statistics
import subprocess
import threading
import time
from collections import deque

import numpy as np

from .config import find_bin
from .platform_utils import popen_kwargs

SR = 8000           # analysis sample rate (mono)
BASELINE_SECONDS = 300
MIN_BASELINE = 45   # seconds of history before z-scores are meaningful
SUSTAIN_SECONDS = 2


def segment_loudness(path, start: float) -> list[tuple[float, float]]:
    """[(t_center_in_recording_seconds, rms_dB)] per 1 s of the segment. Empty when there is no audio."""
    cmd = [find_bin("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn",
           "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=60, **popen_kwargs(low=False))
    except (subprocess.TimeoutExpired, OSError):
        return []
    pcm = np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], dtype=np.int16)
    out = []
    for i in range(0, len(pcm), SR):
        chunk = pcm[i:i + SR]
        if len(chunk) < SR // 2:
            continue
        x = chunk.astype(np.float64) / 32768.0
        rms = float(np.sqrt(np.mean(x * x)))
        out.append((start + i / SR + len(chunk) / SR / 2, max(-90.0, 20 * np.log10(rms + 1e-9))))
    return out


class AudioMonitor(threading.Thread):
    """Watches a Session's segment list; exposes z-scores by recording time and fires sustained-loud triggers."""

    def __init__(self, session, dcfg, on_trigger=None):
        super().__init__(daemon=True, name=f"audio-{session.channel}")
        self.sess = session
        self.sigma = float(dcfg.audio_sigma)
        self.on_trigger = on_trigger
        self.log = logging.getLogger(f"clipper.{session.channel}")
        self.lock = threading.Lock()
        self.points: deque = deque(maxlen=4000)   # (t, db, z)
        self._base: deque = deque(maxlen=BASELINE_SECONDS)
        self._done = 0
        self._streak = 0
        self._streak_peak = 0.0
        self._fired = False

    # -- queries ---------------------------------------------------------------------------
    def series(self, a: float, b: float) -> list[tuple[float, float, float]]:
        with self.lock:
            return [p for p in self.points if a <= p[0] < b]

    def z_max(self, a: float, b: float) -> float:
        s = self.series(a, b)
        return max((p[2] for p in s), default=0.0)

    # -- worker ----------------------------------------------------------------------------
    def run(self):
        while True:
            segs = self.sess.segments()
            progressed = False
            # only consume a segment once its wall-clock anchor exists (anchors are 1:1 with rows)
            while self._done < len(segs) and len(self.sess.anchors) > self._done:
                path, start, _ = segs[self._done]
                self._done += 1
                progressed = True
                try:
                    for t, db in segment_loudness(path, start):
                        self._add(t, db)
                except Exception:
                    self.log.exception("audio analysis failed")
            if self.sess.ended.is_set() and self._done >= len(self.sess.segments()):
                return
            if not progressed:
                time.sleep(1)

    def _z(self, db: float) -> float:
        if len(self._base) < MIN_BASELINE:
            return 0.0
        vals = list(self._base)
        med = statistics.median(vals)
        mad = statistics.median(abs(v - med) for v in vals) * 1.4826
        return (db - med) / max(mad, 1.5)   # 1.5 dB floor so a quiet stream does not make noise look huge

    def _add(self, t: float, db: float):
        z = float(self._z(db))
        with self.lock:
            self.points.append((t, db, z))
        self._base.append(float(db))
        if z >= self.sigma:
            self._streak += 1
            self._streak_peak = max(self._streak_peak, z)
            if self._streak >= SUSTAIN_SECONDS and not self._fired:
                self._fired = True
                if self.on_trigger:
                    wall = self.sess.wall_pos(t)
                    self.log.info("audio trigger z=%.1f at rec %.0fs", self._streak_peak, t)
                    try:
                        self.on_trigger(wall, self._streak_peak)
                    except Exception:
                        self.log.exception("on_trigger failed")
        else:
            self._streak, self._streak_peak, self._fired = 0, 0.0, False
