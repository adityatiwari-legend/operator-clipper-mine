"""Senses: local, free perception of a video, merged into one attention curve.

Stage 1 of the attention brain. Everything here is offline (ffmpeg + MediaPipe) and has no
dependency on the rest of the clipper package, so it can be imported on its own.

TIME BASE
    Every returned "t" is in SOURCE MEDIA seconds (the `start` offset is included), so signals
    from different senses and caller series (chat, loudness, words) share one clock.
    For a clip analysed from 0, t is simply the clip time.

PUBLIC API
    ensure_models(root, download=True) -> {"face_landmarker": status, "yamnet": status}
        status in "ok" | "downloaded" | "missing" | "bad_hash" | "download_failed:<err>"
    available(root=None) -> bool                   mediapipe importable and both models verified
    unavailable_reason(root=None) -> str           "" when available
    sound_events(src, start=0.0, dur=None, root=None) -> [{"t", "laughter","scream","cheer",
                                                          "gasp","impact","music","speech"}]
        one row per ~0.975 s YAMNet frame (t = frame centre); each group = max class score.
    sound_group_classes(root=None) -> {group: [exact YAMNet class names matched]}
    faces(src, start=0.0, dur=None, fps=2.0, crop=None, width=640, root=None) -> [
        {"t", "faces_n", "shock", "laugh", "intensity", "talking_n",
         "faces": [{"id", "box":[x,y,w,h] (0..1 in the FULL source frame), "jaw","eyes","smile",
                    "brow","mouth","shock","laugh","intensity","talking"}]}]
        crop=(x,y,w,h) in source pixels (use the facecam rect for streams: far more accurate).
        intensity = deviation of the face's expression from its OWN rolling baseline.
    motion(src, start=0.0, dur=None, fps=4.0) -> [{"t","motion" (0..1),"diff","cut","flash","bright"}]
    speech_pace(words, start, end, step=1.0) -> [{"t","wps","caps","exclaim","phrases","laugh","marks"}]
        words: whisper tuples (text, start, end) [clipper.captions format] or (start, end, text);
        times in the same base as `start`/`end`.
    attention_curve(signals, weights, start, end, step=1.0) -> [{"t","v","why":[..],"events":{..}}]
        signals keys: chat, loudness ([{"t","v"}]), sound_events, face, motion, speech (raw outputs
        above). Missing keys are skipped and the remaining weights renormalised.
    peaks(curve, n, min_gap=20.0, min_v=0.35) -> [{"t","v","why"}]
    timeline_lines(curve_or_signals, a, b, max_lines=12) -> [str]   "t=14 laughter 0.82, face shock 0.7"
    burst_times(peak_t, n=8, spacing=0.5, lead=2.0) -> [float]
    pick_burst_frames(times, signals, k=4) -> [float]     frames worth showing to the judge
    analyse(src, start, dur, words=None, chat=None, loudness=None, weights=None, crop=None,
            budget="full"|"audio"|"off", root=None, faces_fps=2.0) -> {"curve","peaks","signals","timing","reason"?}
        budget "full" = sound + face + motion + speech; "audio" = sound (+ speech/chat/loudness
        supplied by the caller); "off" = only the caller's series. "timing" is seconds per sense.

Degrades gracefully: when mediapipe or a model is missing, sound/face return [] and analyse()
reports "reason"; motion, speech and the curve keep working.
"""
from __future__ import annotations

import bisect
import hashlib
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

log = logging.getLogger("clipper.senses")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS = {
    "face_landmarker": ("face_landmarker.task",
                        "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
                        "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"),
    "yamnet": ("yamnet.tflite",
               "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf",
               "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"),
}
SOUND_GROUPS = ("laughter", "scream", "cheer", "gasp", "impact", "music", "speech")
# exact YAMNet class names (or comma-separated parts of a name), matched case-insensitively
_GROUP_NAMES = {
    "laughter": ["laughter", "baby laughter", "giggle", "snicker", "belly laugh", "chuckle", "chortle"],
    "scream": ["screaming", "shout", "yell", "bellow", "whoop", "battle cry", "children shouting"],
    "cheer": ["cheering", "applause", "clapping", "crowd", "hubbub", "speech babble", "chant"],
    "gasp": ["gasp", "sigh", "wail", "moan", "crying", "sobbing"],
    "impact": ["explosion", "gunshot", "gunfire", "boom", "burst", "pop", "smash", "crash",
               "glass", "shatter", "bang"],
    "speech": ["speech", "conversation", "narration"],
}
CHUNK_S = 600.0

_tl = threading.local()


# ---------------------------------------------------------------- models
def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def ensure_models(root: Path | str | None = None, download: bool = True) -> dict:
    """Verify (and if allowed, download) the pinned models under <root>/models. Never raises."""
    root = Path(root) if root else PROJECT_ROOT
    mdir = root / "models"
    out = {}
    for key, (fname, sha, url) in MODELS.items():
        p = mdir / fname
        try:
            if p.exists():
                out[key] = "ok" if _sha(p) == sha else "bad_hash"
                if out[key] == "ok" or not download:
                    continue
            elif not download:
                out[key] = "missing"
                continue
            mdir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=mdir, suffix=".part")
            os.close(fd)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "clipper-senses"})
                with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                if _sha(Path(tmp)) != sha:
                    out[key] = "bad_hash"
                    continue
                os.replace(tmp, p)
                out[key] = "downloaded"
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except Exception as e:  # noqa: BLE001
            out[key] = f"download_failed:{e}"[:120]
    return out


def download_models(root: Path | str | None = None, progress=print, opener=None, models: dict | None = None) -> dict:
    """The `python -m clipper models` command: fetch each pinned model into <root>/models, skipping files that are already
    there with the right hash. Downloads go to a .part file, are hash-checked, then renamed over the target (atomic), so
    a failed or tampered download never leaves a bad model behind. `progress(text)` gets clear one-line updates.
    Returns {key: "ok" | "downloaded" | "bad_hash" | "download_failed:<err>"}; anything but ok / downloaded is a failure.
    opener(url) -> file-like with .read(n) / .headers (default: urllib), models (default MODELS) are for tests."""
    root = Path(root) if root else PROJECT_ROOT
    mdir = root / "models"
    out: dict = {}
    for key, (fname, sha, url) in (models or MODELS).items():
        p = mdir / fname
        try:
            if p.exists() and _sha(p) == sha:
                progress(f"{fname}: already here, hash OK")
                out[key] = "ok"
                continue
            if p.exists():
                progress(f"{fname}: present but the hash does not match, downloading it again")
            mdir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=mdir, prefix=fname + ".", suffix=".part")
            os.close(fd)
            try:
                if opener is not None:
                    resp = opener(url)
                else:
                    resp = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "operator-clipper"}), timeout=120)
                total = int((getattr(resp, "headers", None) or {}).get("Content-Length") or 0)
                got, last = 0, -1
                h = hashlib.sha256()
                with resp, open(tmp, "wb") as f:
                    while chunk := resp.read(1 << 20):
                        f.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                        pct = int(got * 100 / total) if total else -1
                        if pct != last and (pct < 0 or pct % 10 == 0 or pct == 100):
                            last = pct
                            progress(f"{fname}: downloading {got / 1e6:.1f}" + (f" of {total / 1e6:.1f} MB ({pct}%)" if total else " MB"))
                    f.flush()
                    os.fsync(f.fileno())
                if h.hexdigest() != sha:
                    progress(f"{fname}: HASH MISMATCH (expected {sha[:12]}..., got {h.hexdigest()[:12]}...). Not installed.")
                    out[key] = "bad_hash"
                    continue
                try:
                    os.chmod(tmp, 0o644)
                except OSError:
                    pass
                os.replace(tmp, p)
                progress(f"{fname}: downloaded and verified ({got / 1e6:.1f} MB) -> {p}")
                out[key] = "downloaded"
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except Exception as e:  # noqa: BLE001
            progress(f"{fname}: download failed: {e}")
            out[key] = f"download_failed:{e}"[:160]
    return out


def _model_path(key: str, root) -> Path:
    return (Path(root) if root else PROJECT_ROOT) / "models" / MODELS[key][0]


def unavailable_reason(root=None) -> str:
    try:
        import mediapipe  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return f"mediapipe not importable: {e}"[:160]
    st = ensure_models(root, download=False)
    bad = {k: v for k, v in st.items() if v != "ok"}
    return f"models not ready: {bad}" if bad else ""


def available(root=None) -> bool:
    return not unavailable_reason(root)


# ---------------------------------------------------------------- ffmpeg helpers
def _bin(name: str) -> str:
    try:
        from .config import find_bin
        return find_bin(name) or name
    except Exception:  # noqa: BLE001  (module used on its own)
        return name


def _pk() -> dict:
    """No console window on Windows; empty elsewhere."""
    try:
        from .platform_utils import popen_kwargs
        return popen_kwargs()
    except Exception:  # noqa: BLE001
        return {}


def _probe(src) -> tuple[int, int, float]:
    r = subprocess.run([_bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "default=nw=1", str(src)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", **_pk())
    d = dict(l.split("=", 1) for l in r.stdout.split() if "=" in l)
    try:
        dur = float(d.get("duration", 0) or 0)
    except ValueError:
        dur = 0.0
    return int(d.get("width", 0) or 0), int(d.get("height", 0) or 0), dur


def _seek_args(start, dur) -> list[str]:
    a = []
    if start and start > 0:
        a += ["-ss", f"{start:.3f}"]
    return a


def _dur_args(dur) -> list[str]:
    return ["-t", f"{dur:.3f}"] if dur else []


def _frame_stream(src, start, dur, vf: str, w: int, h: int, pix: str, hwaccel: bool):
    """Yield raw frames (bytes) from one ffmpeg decode, never holding more than one frame."""
    def run(hw):
        cmd = [_bin("ffmpeg"), "-v", "error", "-nostdin"]
        if hw:
            cmd += ["-hwaccel", "videotoolbox"]
        cmd += _seek_args(start, dur) + ["-i", str(src)] + _dur_args(dur) + \
               ["-an", "-sn", "-vf", vf, "-f", "rawvideo", "-pix_fmt", pix, "-"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_pk())

    size = w * h * (3 if pix == "rgb24" else 1)
    # -hwaccel videotoolbox exists on macOS only; elsewhere decode in software
    for hw in ([True, False] if hwaccel and sys.platform == "darwin" else [False]):
        p = run(hw)
        got = 0
        try:
            while True:
                buf = p.stdout.read(size)
                if len(buf) < size:
                    break
                got += 1
                yield buf
        finally:
            p.stdout.close()
            p.kill()
            p.wait()
        if got:
            return


# ---------------------------------------------------------------- 1. sound events
def _classifier(root):
    c = getattr(_tl, "yamnet", None)
    if c is None:
        from mediapipe.tasks.python import BaseOptions, audio
        c = audio.AudioClassifier.create_from_options(audio.AudioClassifierOptions(
            base_options=BaseOptions(model_asset_path=str(_model_path("yamnet", root))),
            max_results=-1, running_mode=audio.RunningMode.AUDIO_CLIPS))
        _tl.yamnet = c
        _tl.yamnet_map = None
    return c


def _build_group_map(names: list[str]) -> dict[str, list[int]]:
    m = {g: [] for g in SOUND_GROUPS}
    wanted = {g: set(v) for g, v in _GROUP_NAMES.items()}
    for i, n in enumerate(names):
        low = n.lower()
        parts = {p.strip() for p in low.split(",")} | {low}
        for g, ws in wanted.items():
            if parts & ws:
                m[g].append(i)
        if (low == "music" or (low.endswith(" music") and "musical" not in low)
                or low in ("jingle (music)", "music of latin america", "music of africa",
                           "music of asia", "music of bollywood", "music for children")):
            m["music"].append(i)
    return m


def sound_group_classes(root=None) -> dict:
    """Exact YAMNet class names matched per group (for inspection/tests)."""
    if not available(root):
        return {}
    c = _classifier(root)
    from mediapipe.tasks.python.components.containers import audio_data as AD
    r = c.classify(AD.AudioData.create_from_array(np.zeros(16000, np.float32), 16000))
    cats = r[0].classifications[0].categories
    names = [None] * 521
    for x in cats:
        names[x.index] = x.category_name
    gm = _build_group_map(names)
    return {g: [names[i] for i in ix] for g, ix in gm.items()}


def _pcm16k(src, start, dur) -> np.ndarray:
    cmd = [_bin("ffmpeg"), "-v", "error", "-nostdin"] + _seek_args(start, dur) + ["-i", str(src)] + \
          _dur_args(dur) + ["-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"]
    out = subprocess.run(cmd, capture_output=True, **_pk()).stdout
    return np.frombuffer(out, dtype=np.float32)


def sound_events(src, start: float = 0.0, dur: float | None = None, root=None) -> list[dict]:
    """YAMNet per-frame sound groups. [] when mediapipe/models are unavailable or no audio."""
    if not available(root):
        return []
    from mediapipe.tasks.python.components.containers import audio_data as AD
    try:
        c = _classifier(root)
    except Exception as e:  # noqa: BLE001
        log.warning("yamnet unavailable: %s", e)
        return []
    if dur is None:
        dur = max(0.0, _probe(src)[2] - start)
    rows = []
    off = 0.0
    while off < dur - 0.5:
        d = min(CHUNK_S, dur - off)
        wav = _pcm16k(src, start + off, d)
        if len(wav) < 16000 * 0.975:
            break
        res = c.classify(AD.AudioData.create_from_array(wav, 16000))
        gm = getattr(_tl, "yamnet_map", None)
        for r in res:
            cats = r.classifications[0].categories
            if gm is None:
                names = [None] * 521
                for x in cats:
                    names[x.index] = x.category_name
                gm = _tl.yamnet_map = _build_group_map(names)
            sc = np.zeros(521, np.float32)
            for x in cats:
                sc[x.index] = x.score
            row = {"t": round(start + off + r.timestamp_ms / 1000.0 + 0.4875, 3)}
            for g in SOUND_GROUPS:
                row[g] = round(float(sc[gm[g]].max()), 4) if gm[g] else 0.0
            rows.append(row)
        off += d
    return rows


# ---------------------------------------------------------------- 2. faces
def _landmarker(root):
    fl = getattr(_tl, "face", None)
    if fl is None:
        import mediapipe as mp  # noqa: F401
        from mediapipe.tasks.python import BaseOptions, vision
        fl = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
            base_options=BaseOptions(model_asset_path=str(_model_path("face_landmarker", root))),
            output_face_blendshapes=True, num_faces=4, running_mode=vision.RunningMode.VIDEO))
        _tl.face = fl
        _tl.face_ts = 0
    return fl


def _iou(a, b) -> float:
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    u = a[2] * a[3] + b[2] * b[3] - inter
    return inter / u if u > 0 else 0.0


def _clip01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def _expr(jaw, eyes, smile, brow, mouth_low):
    shock = _clip01(jaw / 0.4) * _clip01((eyes + brow) / 0.6)
    laugh = _clip01(smile / 0.6) * _clip01(jaw / 0.3)
    mouth = _clip01(0.7 * jaw + 0.3 * mouth_low)
    return shock, laugh, mouth


def faces(src, start: float = 0.0, dur: float | None = None, fps: float = 2.0, crop=None,
          width: int = 640, root=None, hwaccel: bool = False) -> list[dict]:
    """Blendshape face reading. [] when unavailable. See module docstring for the schema."""
    if not available(root):
        return []
    import mediapipe as mp
    try:
        fl = _landmarker(root)
    except Exception as e:  # noqa: BLE001
        log.warning("face landmarker unavailable: %s", e)
        return []
    W, H, _d = _probe(src)
    if not W:
        return []
    cx, cy, cw, ch = (int(v) for v in crop) if crop else (0, 0, W, H)
    cw, ch = max(2, min(cw, W - cx)), max(2, min(ch, H - cy))
    ow = int(width) // 2 * 2
    oh = max(2, int(round(ch * ow / cw / 2)) * 2)
    vf = (f"crop={cw}:{ch}:{cx}:{cy}," if crop else "") + f"fps={fps},scale={ow}:{oh}:flags=bilinear"
    tracks: list[dict] = []   # {"id","box","hist":[expr],"mouth":[..],"last":i}
    nid = 0
    out = []
    base_ts = _tl.face_ts + 1000
    for i, raw in enumerate(_frame_stream(src, start, dur, vf, ow, oh, "rgb24", hwaccel)):
        fr = np.frombuffer(raw, dtype=np.uint8).reshape(oh, ow, 3)
        ts = base_ts + int(i * 1000.0 / fps)
        res = fl.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=fr), ts)
        _tl.face_ts = ts
        fs = []
        for lm, bs in zip(res.face_landmarks, res.face_blendshapes):
            xs = [p.x for p in lm]
            ys = [p.y for p in lm]
            x0, x1, y0, y1 = max(0, min(xs)), min(1, max(xs)), max(0, min(ys)), min(1, max(ys))
            box = [(cx + x0 * cw) / W, (cy + y0 * ch) / H, (x1 - x0) * cw / W, (y1 - y0) * ch / H]
            d = {c.category_name: c.score for c in bs}
            jaw = d.get("jawOpen", 0.0)
            eyes = (d.get("eyeWideLeft", 0.0) + d.get("eyeWideRight", 0.0)) / 2
            smile = (d.get("mouthSmileLeft", 0.0) + d.get("mouthSmileRight", 0.0)) / 2
            brow = d.get("browInnerUp", 0.0)
            low = (d.get("mouthLowerDownLeft", 0.0) + d.get("mouthLowerDownRight", 0.0)) / 2
            shock, laugh, mouth = _expr(jaw, eyes, smile, brow, low)
            fs.append({"box": box, "jaw": jaw, "eyes": eyes, "smile": smile, "brow": brow,
                       "mouth": mouth, "shock": shock, "laugh": laugh})
        # greedy IoU tracking
        used = set()
        for f in sorted(fs, key=lambda z: -z["box"][2] * z["box"][3]):
            best, bi = 0.15, None
            for ti, tr in enumerate(tracks):
                if ti in used or i - tr["last"] > 6:
                    continue
                v = _iou(f["box"], tr["box"])
                if v > best:
                    best, bi = v, ti
            if bi is None:
                tracks.append({"id": nid, "box": f["box"], "hist": [], "mouth": [], "last": i})
                bi = len(tracks) - 1
                nid += 1
            used.add(bi)
            tr = tracks[bi]
            tr["box"], tr["last"] = f["box"], i
            e = max(f["shock"], f["laugh"], 0.5 * _clip01(f["jaw"] / 0.8))
            hist = tr["hist"][-30:]
            baseline = float(np.median(hist)) if len(hist) >= 3 else e
            f["intensity"] = _clip01(e - baseline)
            tr["hist"].append(e)
            tr["mouth"].append(f["mouth"])
            m = tr["mouth"][-5:]
            f["talking"] = _clip01(float(np.std(m)) / 0.08) if len(m) >= 3 else 0.0
            f["id"] = tr["id"]
        t = round(start + i / fps, 3)
        out.append({
            "t": t, "faces_n": len(fs), "faces": [{k: (round(v, 4) if isinstance(v, float) else v)
                                                   for k, v in f.items()} for f in fs],
            "shock": round(max((f["shock"] for f in fs), default=0.0), 4),
            "laugh": round(max((f["laugh"] for f in fs), default=0.0), 4),
            "intensity": round(max((f["intensity"] for f in fs), default=0.0), 4),
            "talking_n": sum(1 for f in fs if f["talking"] > 0.5),
        })
    return out


# ---------------------------------------------------------------- 3. motion
def motion(src, start: float = 0.0, dur: float | None = None, fps: float = 4.0,
           hwaccel: bool = False) -> list[dict]:
    """Tiny-frame (160 px RGB) motion energy, hard cuts and brightness flashes (ffmpeg + numpy only)."""
    W, H, _d = _probe(src)
    if not W:
        return []
    ow, oh = 160, max(2, int(round(H * 160 / W / 2)) * 2)
    vf = f"fps={fps},scale={ow}:{oh}:flags=area"
    prev = None
    diffs: list[float] = []
    out = []
    for i, raw in enumerate(_frame_stream(src, start, dur, vf, ow, oh, "rgb24", hwaccel)):
        fr = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)       # RGB so chroma-only cuts count
        bright = float(fr.mean()) / 255.0
        d, cut, flash = 0.0, False, False
        if prev is not None:
            d = float(np.abs(fr - prev[0]).mean()) / 255.0
            med = float(np.median(diffs[-8:])) if diffs else 0.0
            db = abs(bright - prev[1])
            cut = d >= 0.15 and d >= 5 * max(med, 0.004)
            flash = (not cut) and db >= 0.10
            diffs.append(d)
        prev = (fr, bright)
        out.append({"t": round(start + i / fps, 3), "motion": round(min(1.0, d * 4), 4),
                    "diff": round(d, 4), "cut": cut, "flash": flash, "bright": round(bright, 4)})
    return out


# ---------------------------------------------------------------- 4. speech
_PHRASES = re.compile(r"\b(no way|oh my god|omg|what the|holy|bro|wait|what\?|are you kidding|"
                      r"let'?s go+|dude|yo+|no no+|stop)\b", re.I)
_LAUGH = re.compile(r"\[\s*laugh\w*\s*\]|\(\s*laugh\w*\s*\)|\bha(ha)+\b|\bhehe+\b|\blol\b|\blmao\b", re.I)


def _norm_words(words):
    out = []
    for w in words or []:
        if isinstance(w[0], str):
            txt, a, b = w[0], float(w[1]), float(w[2])
        else:
            a, b, txt = float(w[0]), float(w[1]), w[2]
        out.append((txt, a, b))
    return out


def speech_pace(words, start: float, end: float, step: float = 1.0) -> list[dict]:
    """Words per second plus shout/exclaim/laughter markers on a step grid."""
    ws = _norm_words(words)
    starts = [w[1] for w in ws]
    n = max(0, int(math.ceil((end - start) / step)))
    out = []
    for k in range(n):
        t = start + k * step
        lo, hi = t - step, t + 2 * step          # 3-step window centred on the cell
        i0, i1 = bisect.bisect_left(starts, lo), bisect.bisect_left(starts, hi)
        seg = ws[i0:i1]
        txt = " ".join(w[0] for w in seg)
        caps = sum(1 for w in seg if len(re.sub(r"[^A-Za-z]", "", w[0])) >= 3
                   and re.sub(r"[^A-Za-z]", "", w[0]).isupper())
        exclaim = txt.count("!")
        phrases = len(_PHRASES.findall(txt))
        laugh = len(_LAUGH.findall(txt))
        marks = min(1.0, 0.3 * caps + 0.35 * exclaim + 0.35 * phrases + 0.6 * laugh)
        out.append({"t": round(t + step / 2, 3), "wps": round(len(seg) / (hi - lo), 3), "caps": caps,
                    "exclaim": exclaim, "phrases": phrases, "laugh": laugh, "marks": round(marks, 3)})
    return out


# ---------------------------------------------------------------- 5. attention curve
DEFAULT_WEIGHTS = {"chat": 0.30, "loudness": 0.12, "sound_events": 0.26, "face": 0.14,
                   "motion": 0.06, "speech": 0.12}
# smallest meaningful spread per signal, so near-constant signals do not explode into huge z-scores
_SCALE_FLOOR = {"chat": None, "loudness": None, "sound_events": 0.10, "face": 0.08,
                "motion": 0.05, "speech": 0.6}
_SOUND_W = {"laughter": 1.0, "scream": 1.0, "cheer": 0.9, "gasp": 0.8, "impact": 0.7}
_SOUND_LABEL = {"laughter": "laughter", "scream": "screaming", "cheer": "crowd",
                "gasp": "gasp", "impact": "impact"}


def _channels(name: str, pts: list[dict]):
    """-> (times, values, labels) raw per-point channel value and the event label behind it."""
    ts, vs, ls = [], [], []
    for p in pts:
        t = p["t"]
        if name in ("chat", "loudness"):
            v, lab = float(p.get("v", 0) or 0), ("chat spike" if name == "chat" else "loud audio")
        elif name == "sound_events":
            g = max(_SOUND_W, key=lambda k: p.get(k, 0) * _SOUND_W[k])
            v, lab = p.get(g, 0) * _SOUND_W[g], _SOUND_LABEL[g]
        elif name == "face":
            sh, lg, it = p.get("shock", 0), p.get("laugh", 0), p.get("intensity", 0)
            v = max(it, 0.0)
            lab = "face shock" if sh >= lg else "face laugh"
        elif name == "motion":
            v = p.get("motion", 0) + (1.0 if p.get("cut") else 0) + (0.6 if p.get("flash") else 0)
            lab = "cut" if p.get("cut") else "flash" if p.get("flash") else "motion"
        elif name == "speech":
            v = p.get("wps", 0) + 4 * p.get("marks", 0)
            lab = ("laughing words" if p.get("laugh") else "shouting" if p.get("caps")
                   else "exclaiming" if (p.get("exclaim") or p.get("phrases")) else "fast speech")
        else:
            continue
        ts.append(t)
        vs.append(v)
        ls.append(lab)
    return np.array(ts), np.array(vs, dtype=np.float64), ls


def _resample(ts, vs, ls, grid, step):
    """Max-pool each grid cell [t-step/2, t+step/2); empty cells are 0."""
    out = np.zeros(len(grid))
    lab = [""] * len(grid)
    if not len(ts):
        return out, lab
    idx = np.floor((ts - (grid[0] - step / 2)) / step).astype(int)
    for k, v, l in zip(idx, vs, ls):
        if 0 <= k < len(grid) and v >= out[k]:
            out[k], lab[k] = v, l
    return out, lab


def _robust_z(x: np.ndarray, floor) -> np.ndarray:
    med = float(np.median(x))
    mad = 1.4826 * float(np.median(np.abs(x - med)))
    if floor is None:
        floor = 0.08 * float(x.max() - x.min())
    scale = max(mad, floor, 1e-9)
    return np.clip((x - med) / scale, 0.0, 6.0)


def attention_curve(signals: dict, weights: dict | None, start: float, end: float,
                    step: float = 1.0) -> list[dict]:
    """Merge signals into one 0..1 curve. Each signal -> robust z (median/MAD over the span, clipped
    to 0..6, so a permanently loud stream is not always exciting) -> weighted blend.
    v = 0.55 * (2.5 * weighted mean) + 0.45 * strongest weighted channel, capped at 1."""
    n = max(0, int(math.ceil((end - start) / step)))
    if not n:
        return []
    grid = start + np.arange(n) * step + step / 2
    w = dict(DEFAULT_WEIGHTS)
    w.update(weights or {})
    chans = {}
    for name, pts in (signals or {}).items():
        if not pts or name not in DEFAULT_WEIGHTS or w.get(name, 0) <= 0:
            continue
        ts, vs, ls = _channels(name, pts)
        raw, lab = _resample(ts, vs, ls, grid, step)
        z = _robust_z(raw, _SCALE_FLOOR.get(name)) / 6.0
        chans[name] = (z, lab)
    if not chans:
        return [{"t": round(float(t), 3), "v": 0.0, "why": [], "events": {}} for t in grid]
    tot = sum(w[k] for k in chans)
    wn = {k: w[k] / tot for k in chans}
    wmax = max(wn.values())
    mean = sum(wn[k] * chans[k][0] for k in chans)
    top = np.max([wn[k] / wmax * chans[k][0] for k in chans], axis=0)
    v = np.minimum(1.0, 0.55 * np.minimum(1.0, 2.5 * mean) + 0.45 * top)
    v = np.convolve(np.pad(v, 1, mode="edge"), [0.25, 0.5, 0.25], mode="valid")   # light smoothing
    curve = []
    for i in range(n):
        ev = {}
        for k, (z, lab) in chans.items():
            # an event counts by its strength times how much its sense matters in this niche (relative to the
            # strongest weight), so a game cut in a gaming stream does not outrank a laugh or a chat flood
            s = float(z[i]) * wn[k] / wmax
            if s >= 0.25 and lab[i]:
                ev[lab[i]] = max(ev.get(lab[i], 0.0), round(s, 3))
        why = [e for e, _s in sorted(ev.items(), key=lambda kv: -kv[1])[:2]]
        curve.append({"t": round(float(grid[i]), 3), "v": round(float(v[i]), 4), "why": why, "events": ev})
    return curve


def peaks(curve: list[dict], n: int, min_gap: float = 20.0, min_v: float = 0.35) -> list[dict]:
    """Greedy non-maximum suppression: highest first, at least min_gap seconds apart."""
    chosen = []
    for p in sorted(curve, key=lambda p: -p["v"]):
        if p["v"] < min_v or len(chosen) >= n:
            break
        if all(abs(p["t"] - c["t"]) >= min_gap for c in chosen):
            chosen.append({"t": p["t"], "v": p["v"], "why": p.get("why", [])})
    return chosen


# ---------------------------------------------------------------- 6. prompt text + frames
def _events_from_signals(signals: dict, a: float, b: float, thr: float = 0.5) -> dict[int, dict]:
    by: dict[int, dict] = {}

    def add(t, lab, sc):
        if a <= t <= b and sc >= thr:
            d = by.setdefault(int(round(t - a)), {})
            d[lab] = max(d.get(lab, 0), sc)
    for p in signals.get("sound_events", []) or []:
        for g, lab in _SOUND_LABEL.items():
            add(p["t"], lab, p.get(g, 0))
    for p in signals.get("face", []) or []:
        add(p["t"], "face shock", p.get("shock", 0))
        add(p["t"], "face laugh", p.get("laugh", 0))
    for p in signals.get("motion", []) or []:
        if p.get("cut"):
            add(p["t"], "cut", 1.0)
        if p.get("flash"):
            add(p["t"], "flash", 1.0)
    for p in signals.get("speech", []) or []:
        add(p["t"], "speech marks", p.get("marks", 0))
    return by


def timeline_lines(curve_or_signals, a: float, b: float, max_lines: int = 12) -> list[str]:
    """Compact lines for a prompt, times relative to a: 't=14 laughter 0.82, face shock 0.7'."""
    if isinstance(curve_or_signals, dict):
        by = _events_from_signals(curve_or_signals, a, b)
    else:
        by = {}
        for p in curve_or_signals:
            if a <= p["t"] <= b:
                ev = {k: s for k, s in (p.get("events") or {}).items() if s >= 0.5}
                if ev:
                    by.setdefault(int(round(p["t"] - a)), {}).update(ev)
    rows = [(sec, ev) for sec, ev in by.items() if ev]
    if len(rows) > max_lines:
        rows = sorted(rows, key=lambda r: -max(r[1].values()))[:max_lines]
    return [f"t={sec} " + ", ".join(f"{k} {v:.2g}" for k, v in sorted(ev.items(), key=lambda kv: -kv[1])[:3])
            for sec, ev in sorted(rows)]


def burst_times(peak_t: float, n: int = 8, spacing: float = 0.5, lead: float = 2.0) -> list[float]:
    """Frame times for a burst around a peak: from peak-lead, n frames, spacing apart (clamped >= 0)."""
    return [round(max(0.0, peak_t - lead + i * spacing), 3) for i in range(n)]


def pick_burst_frames(times: list[float], signals: dict | None, k: int = 4) -> list[float]:
    """Pick the k most informative frames of a burst (face reaction, then motion/cut), keeping them
    spread out; with no signals, evenly spaced. Returns sorted times."""
    if k >= len(times):
        return list(times)
    score = [0.0] * len(times)
    for name, fn in (("face", lambda p: p.get("intensity", 0) + p.get("shock", 0) * 0.5),
                     ("motion", lambda p: p.get("motion", 0) + (1 if p.get("cut") else 0))):
        pts = (signals or {}).get(name) or []
        if not pts:
            continue
        pt = [p["t"] for p in pts]
        for i, t in enumerate(times):
            j = bisect.bisect_left(pt, t)
            c = [x for x in (j - 1, j) if 0 <= x < len(pts)]
            if c:
                near = min(c, key=lambda x: abs(pt[x] - t))
                score[i] += fn(pts[near])
    if not any(score):
        step = (len(times) - 1) / max(1, k - 1)
        return [times[int(round(i * step))] for i in range(k)]
    chosen: list[int] = []
    gap = max(1, len(times) // (k + 1))
    for i in sorted(range(len(times)), key=lambda i: -score[i]):
        if all(abs(i - c) >= gap for c in chosen):
            chosen.append(i)
        if len(chosen) == k:
            break
    for i in range(len(times)):               # top up if spacing rejected too many
        if len(chosen) == k:
            break
        if i not in chosen:
            chosen.append(i)
    return sorted(times[i] for i in chosen)


# ---------------------------------------------------------------- 7. analyse
def analyse(src, start: float = 0.0, dur: float | None = None, words=None, chat=None, loudness=None,
            weights=None, crop=None, budget: str = "full", root=None, faces_fps: float = 2.0) -> dict:
    """Run the senses allowed by `budget` and return curve, peaks, raw signals, timing, reason."""
    if dur is None:
        dur = max(0.0, _probe(src)[2] - start)
    end = start + dur
    signals: dict = {}
    timing: dict = {}
    reasons = []

    def timed(name, fn):
        t0 = time.time()
        try:
            r = fn()
        except Exception as e:  # noqa: BLE001
            log.warning("sense %s failed: %s", name, e)
            reasons.append(f"{name} failed: {e}"[:140])
            r = []
        timing[name] = round(time.time() - t0, 2)
        return r

    jobs = {}
    if budget in ("full", "audio"):
        why = unavailable_reason(root)
        if why:
            reasons.append(why)
        else:
            jobs["sound_events"] = lambda: sound_events(src, start, dur, root)
            if budget == "full":
                jobs["face"] = lambda: faces(src, start, dur, fps=faces_fps, crop=crop, root=root)
    if budget == "full":
        jobs["motion"] = lambda: motion(src, start, dur)
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
            futs = {k: ex.submit(timed, k, fn) for k, fn in jobs.items()}
            for k, f in futs.items():
                signals[k] = f.result()
    if words:
        signals["speech"] = timed("speech", lambda: speech_pace(words, start, end))
    if chat:
        signals["chat"] = list(chat)
    if loudness:
        signals["loudness"] = list(loudness)
    signals = {k: v for k, v in signals.items() if v}
    curve = attention_curve(signals, weights, start, end)
    out = {"curve": curve, "peaks": peaks(curve, 5), "signals": signals, "timing": timing}
    if reasons:
        out["reason"] = "; ".join(reasons)
    return out
