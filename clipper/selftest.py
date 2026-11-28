"""`python -m clipper selftest`: an offline end to end check of the whole machine, in a throwaway data folder.

No AI, no accounts, no network, no posting. It makes a 40 s synthetic stream with ffmpeg (a test picture and a sine tone
with a loud burst at 20 s), then runs the same functions the past-stream (vod) pipeline uses: per-second loudness, the
rolling z-score, audio peak detection, candidate ranking and cutter.analyse_and_render in no-AI mode. It then checks the
1080x1920 clip has audio, applies the watermark, builds the YouTube upload body, does an Instagram dry run, and starts
the review page on a free port to fetch / and /api/clips. A PASS / FAIL table is printed; exit code 1 on any failure.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import config as C
from .platform_utils import popen_kwargs

DURATION = 40
BURST_AT = 20.0


def _run(cmd: list[str], timeout: float = 300):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          **popen_kwargs(low=False))


def make_synthetic_stream(out: Path) -> Path:
    """1280x720 / 30 fps / 40 s: testsrc2 picture, quiet 440 Hz tone, and a 2 s volume burst at 20 s."""
    ff = C.find_bin("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found")
    audio = (f"sine=frequency=440:sample_rate=48000:duration={DURATION},volume=0.3,"
             f"volume=volume='if(between(t,{BURST_AT:g},{BURST_AT + 2:g}),12,1)':eval=frame")
    r = _run([ff, "-hide_banner", "-loglevel", "error", "-y",
              "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={DURATION}",
              "-f", "lavfi", "-i", audio,
              "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
              "-t", str(DURATION), "-movflags", "+faststart", str(out)])
    if r.returncode != 0 or not out.is_file():
        raise RuntimeError("ffmpeg could not make the test stream: " + (r.stderr or "")[-300:])
    return out


def probe_streams(path: Path) -> dict:
    fp = C.find_bin("ffprobe")
    if not fp:
        raise RuntimeError("ffprobe not found")
    r = _run([fp, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], 60)
    info = json.loads(r.stdout or "{}")
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    return {"w": int(v["width"]) if v else 0, "h": int(v["height"]) if v else 0, "audio": a is not None,
            "duration": float((info.get("format") or {}).get("duration") or 0)}


class _Steps:
    def __init__(self):
        self.rows: list[tuple[str, str, str, float]] = []
        self.failed = False

    def run(self, name: str, fn):
        t0 = time.time()
        try:
            detail = fn() or ""
            self.rows.append(("PASS", name, str(detail), time.time() - t0))
            return True
        except Exception as e:  # noqa: BLE001
            self.failed = True
            self.rows.append(("FAIL", name, f"{e.__class__.__name__}: {e}"[:300], time.time() - t0))
            return False

    def skip(self, name: str, why: str):
        self.failed = True
        self.rows.append(("FAIL", name, "skipped: " + why, 0.0))

    def table(self) -> str:
        w = max([len(r[1]) for r in self.rows] + [4])
        lines = [f"{'RESULT':<6}  {'STEP':<{w}}  {'TIME':>6}  DETAIL"]
        for res, name, detail, secs in self.rows:
            lines.append(f"{res:<6}  {name:<{w}}  {secs:5.1f}s  {detail}")
        n_fail = sum(1 for r in self.rows if r[0] == "FAIL")
        lines.append("")
        lines.append("ALL PASSED" if not n_fail else f"{n_fail} step(s) FAILED")
        return "\n".join(lines)


def _http_get(url: str, key: str, timeout: float = 20):
    req = urllib.request.Request(url, headers={"Cookie": f"clipper_ui={key}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def run(keep: bool = False) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="clipper-selftest-"))
    saved = {k: os.environ.get(k) for k in ("CLIPPER_DATA_DIR", "CLIPPER_SECRETS")}
    os.environ["CLIPPER_DATA_DIR"] = str(tmp / "data")
    os.environ["CLIPPER_SECRETS"] = "file"
    steps = _Steps()
    t_all = time.time()
    print(f"selftest: working in {tmp} (offline, no AI, no accounts)", flush=True)
    srv = None
    try:
        cfg = C.load(str(C.ROOT / "config.example.toml"))
        cfg.ensure_dirs()
        cfg.ai.enabled = False            # no-AI mode: heuristic range and templated text, same as `vod` with the AI off
        cfg.captions.enabled = False      # no whisper needed
        cfg.notify.enabled = False
        src = tmp / "stream.mp4"
        st: dict = {}

        if steps.run("tools: ffmpeg + ffprobe", lambda: (C.find_bin("ffmpeg") and C.find_bin("ffprobe") and "found") or
                     (_ for _ in ()).throw(RuntimeError("ffmpeg or ffprobe not found"))):
            steps.run("make 40 s 1280x720 test stream", lambda: (make_synthetic_stream(src),
                                                                 f"{src.stat().st_size / 1e6:.1f} MB")[1])
        else:
            steps.skip("make 40 s 1280x720 test stream", "ffmpeg is missing")

        def detect():
            from . import audio as audiomod
            from . import vod
            pts = vod.loudness(src)
            if len(pts) < DURATION - 2:
                raise RuntimeError(f"expected about {DURATION} loudness points, got {len(pts)}")
            loud_t, loud_db = max(pts, key=lambda p: p[1])
            med = sorted(p[1] for p in pts)[len(pts) // 2]
            if abs(loud_t - (BURST_AT + 1)) > 2.5 or loud_db - med < 10:
                raise RuntimeError(f"loudest second is t={loud_t:.1f}s (+{loud_db - med:.0f} dB), expected the burst near {BURST_AT:g}s")
            old = audiomod.MIN_BASELINE
            audiomod.MIN_BASELINE = 10          # live streams wait 45 s for a baseline; the test file is only 40 s long
            try:
                zs = vod.audio_z(pts)
            finally:
                audiomod.MIN_BASELINE = old
            peaks = vod.audio_peaks(zs, float(cfg.detect.audio_sigma))
            cands = vod.build_candidates([], peaks, zs, [], key="vod-selftest", dl_start=0.0, dl_end=float(DURATION),
                                         dcfg=cfg.detect, max_clips=3)
            if not peaks or not cands:
                raise RuntimeError(f"no audio peak / candidate found ({len(peaks)} peaks, {len(cands)} candidates)")
            st.update(zs=zs, cand=cands[0])
            return f"burst at {loud_t:.1f}s (+{loud_db - med:.0f} dB), {len(peaks)} peak(s), {len(cands)} candidate(s), best {cands[0]['source']} at {cands[0]['offset']:.1f}s"
        if src.is_file():
            steps.run("detect the loud moment (vod functions)", detect)
        else:
            steps.skip("detect the loud moment (vod functions)", "no test stream")

        from .store import Store
        store = Store(cfg.db_path)

        def cut():
            from . import cutter, vod
            cand = st["cand"]
            zs = st["zs"]
            zt = [p[0] for p in zs]
            f = float(cand["offset"])
            a, b = max(0.0, f - cfg.clip.context_before), min(float(DURATION), f + cfg.clip.context_after)
            spike = dict(cand["spike"])
            spike["wall_ts"] = time.time()
            cid = "selftest-clip"
            ctx = cutter.make_ctx(cfg, "vod-selftest", "twitch", "Selftest", "", "Selftest stream",
                                  "https://www.twitch.tv/selftest", spike, "selftest")
            ctx["spike_rel"] = f - a
            ctx["lang"] = "en"
            ctx["timeline"] = vod.build_rows(a, b, 0.0, [], zs, zt)
            dec = cutter.analyse_and_render(cfg, store, cid, ctx, src, a, b - a, no_ai=True)
            if dec.get("status") not in ("pending", "rejected"):
                raise RuntimeError(f"clip status {dec.get('status')}")
            p = cfg.clips_dir / cid / "clip.mp4"
            info = probe_streams(p)
            if (info["w"], info["h"]) != (1080, 1920):
                raise RuntimeError(f"clip is {info['w']}x{info['h']}, expected 1080x1920")
            if not info["audio"]:
                raise RuntimeError("clip has no audio track")
            if info["duration"] < 3:
                raise RuntimeError(f"clip is only {info['duration']:.1f}s long")
            st["clip"], st["cid"] = p, cid
            return f"1080x1920, {info['duration']:.0f}s, audio ok, layout {dec.get('layout')}, status {dec['status']}"
        if "cand" in st:
            steps.run("cut a 1080x1920 clip (no-AI render)", cut)
        else:
            steps.skip("cut a 1080x1920 clip (no-AI render)", "no candidate")

        def watermark():
            from . import watermark as wm
            out = tmp / "wm" / "clip-wm.mp4"
            wm.apply(cfg, st["clip"], "@selftest", out)
            info = probe_streams(out)
            if (info["w"], info["h"]) != (1080, 1920) or not info["audio"]:
                raise RuntimeError(f"watermarked clip is {info['w']}x{info['h']}, audio={info['audio']}")
            return f"{out.stat().st_size / 1e6:.1f} MB, audio kept"
        if "clip" in st:
            steps.run("watermark the clip", watermark)
        else:
            steps.skip("watermark the clip", "no clip")

        def yt_body():
            from . import youtube
            body = youtube.build_body(cfg, store.get(st["cid"]))
            sn, stt = body["snippet"], body["status"]
            if not sn["title"] or len(sn["title"]) > 100 or not stt.get("privacyStatus"):
                raise RuntimeError(f"bad body: {body}")
            return f"title {sn['title'][:40]!r}, privacy {stt['privacyStatus']}"
        if "clip" in st:
            steps.run("YouTube upload body (no network)", yt_body)
        else:
            steps.skip("YouTube upload body (no network)", "no clip")

        def ig_dry():
            from . import instagram
            acct = {"id": "ig-selftest", "name": "Selftest IG", "platform": "instagram", "remote_id": "0"}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = instagram.publish_to(cfg, acct, store.get(st["cid"]), dry_run=True)
            if res is not None or "IG DRY RUN" not in buf.getvalue():
                raise RuntimeError("dry run did not print its plan")
            return "plan printed, nothing sent"
        if "clip" in st:
            steps.run("Instagram dry run (no network)", ig_dry)
        else:
            steps.skip("Instagram dry run (no network)", "no clip")

        def review_page():
            nonlocal srv
            from . import review
            srv = review.make_server(cfg, port=0)
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True, name="selftest-review").start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            code, html = _http_get(base + "/", srv.ui_key)
            if code != 200 or "Operator Clipper" not in html:
                raise RuntimeError(f"GET / gave {code}")
            code, body = _http_get(base + "/api/clips", srv.ui_key)
            data = json.loads(body)
            if code != 200 or data.get("ok") is False or "clips" not in data:
                raise RuntimeError(f"GET /api/clips gave {code}")
            ids = [c.get("id") for c in data["clips"]]
            if "clip" in st and st["cid"] not in ids:
                raise RuntimeError("the new clip is not in /api/clips")
            code, body = _http_get(base + "/api/setup", srv.ui_key)
            if code != 200 or not json.loads(body).get("steps"):
                raise RuntimeError(f"GET /api/setup gave {code}")
            return f"port {srv.server_address[1]}, {len(ids)} clip(s) listed, setup card data ok"
        steps.run("review page: GET / and /api/clips", review_page)
    finally:
        if srv is not None:
            with contextlib.suppress(Exception):
                srv.shutdown()
                srv.server_close()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if keep:
            print(f"selftest: kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print()
    print(steps.table())
    print(f"({time.time() - t_all:.0f}s total)")
    return 1 if steps.failed else 0
