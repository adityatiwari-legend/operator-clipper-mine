"""Per-stream recorder: streamlink -> python pump -> ffmpeg segment muxer."""
from __future__ import annotations

import atexit
import csv
import json
import logging
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import find_bin
from .platform_utils import popen_kwargs

_children: set[subprocess.Popen] = set()
_children_lock = threading.Lock()


def _register(p: subprocess.Popen):
    with _children_lock:
        _children.add(p)


def kill_all_children():
    with _children_lock:
        procs = list(_children)
    for p in procs:
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
    deadline = time.time() + 5
    for p in procs:
        try:
            p.wait(max(0.1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            p.kill()


atexit.register(kill_all_children)


class Session:
    def __init__(self, channel: str, dir: Path, start_wall: float):
        self.channel = channel
        self.dir = Path(dir)
        self.start_wall = start_wall
        self.end_wall: float | None = None
        self.ended = threading.Event()
        # (wall time a segment row first appeared, that segment's end in recording seconds).
        # Anchoring on these keeps cuts aligned even after skipped ad breaks, which make the
        # recording fall behind wall clock (so wall - start_wall drifts over a long stream).
        self.anchors: list[tuple[float, float]] = []
        self._seen = 0
        self.meta: dict = {}
        self.audio = None   # AudioMonitor, attached by the watcher
        threading.Thread(target=self._watch_anchors, daemon=True, name=f"anchors-{channel}").start()

    def _watch_anchors(self):
        while True:
            segs = self.segments()
            now = time.time()
            for _, _, end in segs[self._seen:]:
                self.anchors.append((now, end))
            self._seen = max(self._seen, len(segs))
            if self.ended.is_set():
                return
            time.sleep(1)

    def has_anchor_after(self, wall_ts: float) -> bool:
        return bool(self.anchors) and self.anchors[-1][0] >= wall_ts

    def rec_pos(self, wall_ts: float) -> float:
        """Map a wall-clock time to a recording position (seconds)."""
        anchors = list(self.anchors)
        if not anchors:
            return wall_ts - self.start_wall
        for seen, end in anchors:
            if seen >= wall_ts:
                return max(0.0, end - (seen - wall_ts))
        seen, end = anchors[-1]
        return end + (wall_ts - seen)

    def wall_pos(self, rec: float) -> float:
        """Inverse of rec_pos: map a recording position (seconds) to wall-clock time."""
        anchors = list(self.anchors)
        if not anchors:
            return self.start_wall + rec
        for seen, end in anchors:
            if end >= rec:
                return seen - (end - rec)
        seen, end = anchors[-1]
        return seen + (rec - end)

    def write_meta(self):
        try:
            (self.dir / "meta.json").write_text(json.dumps(self.meta, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    @property
    def csv_path(self) -> Path:
        return self.dir / "segments.csv"

    def segments(self) -> list[tuple[Path, float, float]]:
        """Completed segments as (path, start, end) in recording seconds."""
        out = []
        try:
            with open(self.csv_path, newline="", encoding="utf-8") as f:
                for row in csv.reader(f):
                    if len(row) >= 3:
                        try:
                            out.append((self.dir / row[0], float(row[1]), float(row[2])))
                        except ValueError:
                            pass
        except FileNotFoundError:
            pass
        return out


class Recorder:
    def __init__(self, src, cfg, stop: threading.Event, info=None, on_session=None):
        self.src = src
        self.channel = src.key
        channel = src.key
        self.info = info
        self.on_session = on_session
        self.cfg = cfg
        self.rc = cfg.record
        self.stop = stop
        self.log = logging.getLogger(f"clipper.{channel}")
        self.session: Session | None = None  # most recent (possibly ended)
        self.thread = threading.Thread(target=self._supervise, daemon=True, name=f"rec-{channel}")
        self._sl: subprocess.Popen | None = None
        self._ff: subprocess.Popen | None = None
        self._last_prune = 0.0

    def start(self):
        self.thread.start()

    def current_session(self) -> Session | None:
        s = self.session
        return s if s and not s.ended.is_set() else None

    def session_for(self, wall_ts: float) -> Session | None:
        s = self.session
        if not s or wall_ts < s.start_wall:
            return None
        if s.end_wall is not None and wall_ts > s.end_wall + 5:
            return None
        return s

    def apply_info_to_session(self, sess: Session):
        if self.info is None:
            return
        sess.meta.update(self.info.as_dict())
        sess.write_meta()

    def chat_dir(self) -> Path:
        s = self.current_session()
        return s.dir if s else self.cfg.chat_dir / self.channel

    # ------------------------------------------------------------------
    def _supervise(self):
        while not self.stop.is_set():
            before = self.session
            try:
                self._run_once()
            except Exception:
                self.log.exception("recorder error")
            # streamlink exited without ever getting a stream (offline, plugin not retrying): wait longer
            if self.stop.wait(5 if self.session is not before else 30):
                break
        self._terminate_children()

    def _terminate_children(self):
        for p in (self._sl, self._ff):
            if p and p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass

    def _run_once(self):
        sl_bin = find_bin("streamlink")
        if not sl_bin:
            self.log.error("streamlink not found")
            self.stop.wait(30)
            return
        cmd = [sl_bin, "--loglevel", "info"]
        if self.rc.low_latency and self.src.platform == "twitch":
            cmd.append("--twitch-low-latency")
        # 2 segment threads: segments download in parallel so a busy moment never makes the playlist slip (sequence gaps)
        cmd += ["--stream-segment-threads", str(getattr(self.rc, "segment_threads", 2)),
                "--retry-streams", "30", "--retry-max", "0", "--stdout", self.src.record_url, self.rc.quality]
        self.log.info("waiting for stream: %s", " ".join(cmd[1:]))
        sl = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              bufsize=0, **popen_kwargs(low=False, new_group=True))
        self._sl = sl
        _register(sl)
        threading.Thread(target=self._log_stderr, args=(sl,), daemon=True).start()
        pump = threading.Thread(target=self._pump, args=(sl,), daemon=True, name=f"pump-{self.channel}")
        pump.start()
        while pump.is_alive():
            pump.join(1.0)
            if self.stop.is_set() and sl.poll() is None:
                sl.terminate()
                try:
                    sl.wait(5)
                except subprocess.TimeoutExpired:
                    sl.kill()
        if sl.poll() is None:
            try:
                sl.wait(10)
            except subprocess.TimeoutExpired:
                sl.kill()
        self.log.info("streamlink exited (code %s)", sl.returncode)

    def _log_stderr(self, p):
        for raw in iter(p.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self.log.info("streamlink: %s", line)

    def _pump(self, sl: subprocess.Popen):
        first = sl.stdout.read(65536)
        if not first:
            return
        start_wall = time.time()
        stamp = datetime.fromtimestamp(start_wall).strftime("%Y%m%d-%H%M%S")
        sdir = self.cfg.sessions_dir / self.channel / stamp
        sdir.mkdir(parents=True, exist_ok=True)
        sess = Session(self.channel, sdir, start_wall)
        sess.meta = {"channel": self.channel, "platform": self.src.platform, "url": self.src.url,
                     "start_wall": start_wall,
                     "started_iso": datetime.fromtimestamp(start_wall).astimezone().isoformat()}
        self.apply_info_to_session(sess)
        sess.write_meta()
        # only video + audio: Kick/Twitch also carry timed-metadata (ID3) tracks whose timestamps break the muxer
        # after a gap ("Error submitting a packet to the muxer"), which used to end the whole recording session
        ff_cmd = [find_bin("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
                  "-fflags", "+discardcorrupt", "-i", "pipe:0",
                  "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
                  "-segment_time", str(self.rc.segment_seconds), "-segment_format", "mpegts",
                  "-segment_list", str(sess.csv_path), "-segment_list_type", "csv",
                  str(sdir / "seg_%06d.ts")]
        ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stderr=open(sdir / "ffmpeg.log", "wb"),
                              **popen_kwargs(low=False, new_group=True))
        self._ff = ff
        _register(ff)
        self.session = sess
        self.log.info("STREAM LIVE: recording session %s", sdir)
        if self.on_session:
            try:
                self.on_session(sess)
            except Exception:
                self.log.exception("on_session failed")
        try:
            data = first
            while data:
                ff.stdin.write(data)
                if time.time() - self._last_prune > 600:
                    self._prune()
                data = sl.stdout.read(65536)
        except BrokenPipeError:
            self.log.error("ffmpeg pipe closed unexpectedly")
            if sl.poll() is None:
                sl.terminate()
        finally:
            try:
                ff.stdin.close()
            except OSError:
                pass
            try:
                ff.wait(30)
            except subprocess.TimeoutExpired:
                ff.terminate()
            sess.end_wall = time.time()
            sess.ended.set()
            sess.meta["end_wall"] = sess.end_wall
            sess.write_meta()
            self.log.info("session ended (%s)", sdir.name)

    def _prune(self):
        self._last_prune = time.time()
        cutoff = time.time() - self.rc.keep_hours * 3600
        base = self.cfg.sessions_dir / self.channel
        n = 0
        for ts in base.glob("*/seg_*.ts"):
            try:
                if ts.stat().st_mtime < cutoff:
                    ts.unlink()
                    n += 1
            except OSError:
                pass
        if n:
            self.log.info("pruned %d old segments", n)
