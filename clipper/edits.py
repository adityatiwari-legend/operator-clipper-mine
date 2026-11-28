"""Edit treatments: music bed, sound effects, punch-in zoom, loudness normalisation.

Original stream audio is the default (most top clip Shorts keep it). Music is reserved for emotional story beats;
small effects run as measured experiments on a share of the other clips. Every choice is deterministic per clip id
(sha1 based, no random) so a re-render gives the same result and the results loop can attribute views to a treatment.
The chosen treatment is stored in decision["edit"] (and so in ai_json)."""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import subprocess
from pathlib import Path

from .config import find_bin
from .platform_utils import popen_kwargs

log = logging.getLogger("clipper.edits")

TREATMENTS = ("original", "sfx_hits", "punch_zoom", "sfx_and_zoom", "music_bed")
MUSIC_EXT = {".mp3", ".wav", ".m4a"}
SFX_IMPACT, SFX_POP = "impact-bass-1.mp3", "pop.mp3"

# gain choices (dB). The stream audio is untouched; effects sit below it.
IMPACT_DB = -21.0
POP_DB = -3.0           # pops sit this much under the impact (about -24 dB total): accents, never louder than speech
MUSIC_FADE_IN, MUSIC_FADE_OUT = 0.4, 0.8
ZOOM_MAX, ZOOM_UP, ZOOM_HOLD, ZOOM_DOWN = 1.12, 0.15, 0.5, 0.3


def _h(s: str) -> float:
    """Deterministic float in [0, 1) from a string."""
    return int(hashlib.sha1(s.encode()).hexdigest()[:8], 16) / 0x100000000


def _abs(cfg, p) -> Path:
    pp = Path(str(p)).expanduser()
    return pp if pp.is_absolute() else Path(cfg.root) / pp


def music_tracks(cfg, mood: str) -> list[Path]:
    d = _abs(cfg, cfg.audio.music_dir) / mood
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in MUSIC_EXT and not p.name.startswith("."))


def pick_music(cfg, clip_id: str, moods) -> str:
    for m in moods:
        tracks = music_tracks(cfg, m)
        if tracks:
            return str(tracks[int(_h(clip_id + ":music") * len(tracks)) % len(tracks)])
    return ""


def payoff_clip_time(decision: dict) -> float:
    """Key-moment time in clip seconds. Old decisions have no payoff: first reaction, else 30% into the clip."""
    start = float(decision.get("start", 0.0))
    dur = max(0.1, float(decision.get("end", start + 1.0)) - start)
    p = decision.get("payoff")
    if p is None:
        rs = decision.get("reactions") or []
        p = rs[0]["t"] if rs else start + 0.3 * dur
    return round(min(max(float(p) - start, 0.0), dur), 2)


def pick_treatment(cfg, clip_id: str, decision: dict) -> dict:
    """Returns {"treatment", "music", "mood", "payoff_t", ["wanted"]}. Rules in order: disabled -> original;
    forced; emotional story beat -> music bed (original if no track); deterministic experiment bucket; else original."""
    a = cfg.audio
    mood = decision.get("mood") or "funny"
    out = {"treatment": "original", "music": "", "mood": mood, "payoff_t": payoff_clip_time(decision)}
    if not getattr(a, "enabled", True):
        return out

    def music_bed(moods):
        m = pick_music(cfg, clip_id, moods)
        if m:
            out.update(treatment="music_bed", music=m)
        else:
            out["wanted"] = "music_bed"      # no royalty-free track yet: silently keep the original sound
        return out

    forced = str(getattr(a, "force_treatment", "") or "").strip().lower()
    if forced:
        if forced == "music_bed":
            return music_bed(["emotional", mood])
        if forced in TREATMENTS:
            out["treatment"] = forced
        return out
    event = str(decision.get("event") or "")
    if event in set(getattr(a, "emotional_events", []) or []) or \
            (decision.get("theme") == "story" and mood == "emotional"):
        return music_bed(["emotional"])
    share = float(getattr(a, "experiment_share", 0.0))
    exps = {k: float(v) for k, v in dict(getattr(a, "experiments", {}) or {}).items()
            if k in TREATMENTS and float(v) > 0}
    if exps and _h(clip_id + ":audio") < share:
        x = _h(clip_id + ":exp") * sum(exps.values())
        pick = list(exps)[-1]
        for k, v in exps.items():
            x -= v
            if x <= 0:
                pick = k
                break
        out["treatment"] = pick
    return out


# ---------------------------------------------------------------------------------------------- picture: punch zoom
def zoom_expr(tp: float) -> str:
    """Scale factor over clip time t: 1.00 -> 1.12 over 0.15 s at tp, hold 0.5 s, ease back over 0.3 s (smoothstep)."""
    up = f"clip((t-{tp:.3f})/{ZOOM_UP},0,1)"
    dn = f"clip((t-{tp + ZOOM_UP + ZOOM_HOLD:.3f})/{ZOOM_DOWN},0,1)"
    s = lambda x: f"({x})*({x})*(3-2*({x}))"  # noqa: E731
    return f"(1+{ZOOM_MAX - 1:.2f}*{s(up)}*(1-{s(dn)}))"


def zoom_filter(tp: float, w: int, h: int) -> str:
    """Per-frame zoom of a w x h picture, centred, output stays exactly w x h (even sizes)."""
    z = zoom_expr(tp)
    return (f"scale=w='trunc(iw*{z}/2)*2':h='trunc(ih*{z}/2)*2':eval=frame:flags=bicubic,"
            f"crop={w}:{h}:'(iw-{w})/2':'(ih-{h})/2'")


def wants_zoom(edit) -> bool:
    return bool(edit) and edit.get("treatment") in ("punch_zoom", "sfx_and_zoom")


def wants_sfx(edit) -> bool:
    return bool(edit) and edit.get("treatment") in ("sfx_hits", "sfx_and_zoom")


# ---------------------------------------------------------------------------------------------- audio
def _ffmpeg() -> str:
    return find_bin("ffmpeg") or "ffmpeg"


@functools.lru_cache(maxsize=32)
def peak_offset(path: str) -> float:
    """Seconds into the file where its loudest sample sits (so a hit can be placed with its peak on the payoff)."""
    try:
        import numpy as np
        r = subprocess.run([_ffmpeg(), "-hide_banner", "-loglevel", "error", "-i", path, "-vn", "-ac", "1",
                            "-ar", "8000", "-f", "s16le", "-"], capture_output=True, timeout=30, **popen_kwargs(low=False))
        x = np.frombuffer(r.stdout, dtype="<i2").astype("float32")
        if x.size < 80:
            return 0.0
        env = np.convolve(np.abs(x), np.ones(40) / 40, mode="same")   # 5 ms smoothing
        return float(int(env.argmax()) / 8000.0)
    except Exception as e:  # noqa: BLE001
        log.warning("peak measure failed for %s: %s", path, e)
        return 0.05


@functools.lru_cache(maxsize=32)
def media_duration(path: str) -> float:
    try:
        r = subprocess.run([find_bin("ffprobe") or "ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, **popen_kwargs(low=False))
        return float(r.stdout.strip())
    except Exception:  # noqa: BLE001
        return 0.0


def _lufs(args: list[str]) -> float | None:
    """Integrated loudness of whatever `args` (ffmpeg input options + -i file) describe, or None if unmeasurable."""
    import re
    try:
        r = subprocess.run([_ffmpeg(), "-hide_banner", "-nostats", *args, "-vn", "-af", "ebur128", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, **popen_kwargs(low=False))
        m = re.findall(r"^\s+I:\s+(-?[\d.]+) LUFS", r.stderr, re.M)
        return float(m[-1]) if m else None
    except Exception:  # noqa: BLE001
        return None


def audio_plan(cfg, edit, clip_id: str, dur: float, reactions, first_input: int, has_audio: bool,
               src=None, ss: float = 0.0):
    """Build the audio side of the render.
    Returns (input_args, filter_graph, applied) where filter_graph produces [aout] from [0:a:0] ("" = no audio graph,
    caller maps the stream audio directly), input_args are extra ffmpeg `-i` args numbered from `first_input`."""
    a = cfg.audio
    ln = bool(getattr(a, "loudnorm", True))
    treatment = (edit or {}).get("treatment", "original")
    if not has_audio:
        return [], "", False
    inputs: list[str] = []
    parts: list[str] = []
    nxt = first_input
    stereo = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    cur = "sa"                      # label of the stream audio at the point where effects mix in
    applied = False

    music = (edit or {}).get("music") or ""
    if treatment == "music_bed" and music and Path(music).exists():
        mdur = media_duration(music)
        off = _h(clip_id + ":moff") * max(0.0, mdur - dur - 1.0)
        inputs += ["-stream_loop", "-1", "-ss", f"{off:.2f}", "-t", f"{dur:.3f}", "-i", music]
        mi = nxt
        nxt += 1
        db = float(getattr(a, "music_db", -20))
        # music_db is relative to the stream: measure both and set the bed that many dB under the stream's loudness
        sl = _lufs(["-ss", f"{ss:.3f}", "-t", f"{dur:.3f}", "-i", str(src)]) if src else None
        ml = _lufs(["-ss", f"{off:.2f}", "-t", f"{min(dur, 20):.2f}", "-i", music])
        thr = 0.05
        if sl is not None and ml is not None:
            db = max(-45.0, min(15.0, sl + db - ml))
            thr = max(0.002, min(0.5, 10 ** ((sl + 2) / 20)))   # only passages louder than the stream's average duck the bed
        fo = max(0.0, dur - MUSIC_FADE_OUT)
        parts.append(f"[0:a:0]{stereo},asplit=2[sa][key]")
        parts.append(f"[{mi}:a]{stereo},atrim=0:{dur:.3f},volume={db}dB,afade=t=in:st=0:d={MUSIC_FADE_IN},"
                     f"afade=t=out:st={fo:.3f}:d={MUSIC_FADE_OUT}[mus]")
        # the stream audio keys a compressor on the music: music drops while anyone is talking or the game is loud
        parts.append(f"[mus][key]sidechaincompress=threshold={thr:.4f}:ratio=6:attack=15:release=450:makeup=1[duck]")
        parts.append(f"[sa][duck]amix=inputs=2:normalize=0:duration=first:dropout_transition=0[mix]")
        cur, applied = "mix", True
    elif wants_sfx(edit):
        sfx = _abs(cfg, a.sfx_dir)
        impact, pop = sfx / SFX_IMPACT, sfx / SFX_POP
        hits = []   # (label source, delay seconds, gain dB)
        pt = float((edit or {}).get("payoff_t", 0.0))
        if impact.exists():
            hits.append((str(impact), max(0.0, pt - peak_offset(str(impact))), IMPACT_DB))
        if pop.exists():
            ts = [float(r["t"]) for r in (reactions or []) if 0 <= float(r["t"]) < dur - 0.3
                  and abs(float(r["t"]) - pt) >= 0.3][:4]
            hits += [(str(pop), t, IMPACT_DB + POP_DB) for t in ts]
        if hits:
            files: dict[str, list] = {}
            for i, (f, d, g) in enumerate(hits):
                files.setdefault(f, []).append((i, d, g))
            labels = []
            for f, items in files.items():
                inputs += ["-i", f]
                ii = nxt
                nxt += 1
                if len(items) > 1:
                    parts.append(f"[{ii}:a]{stereo},asplit={len(items)}" + "".join(f"[r{ii}_{k}]" for k in range(len(items))))
                    srcs = [f"r{ii}_{k}" for k in range(len(items))]
                else:
                    parts.append(f"[{ii}:a]{stereo}[r{ii}_0]")
                    srcs = [f"r{ii}_0"]
                for (i, d, g), s in zip(items, srcs):
                    ms = int(round(d * 1000))
                    parts.append(f"[{s}]adelay={ms}|{ms},volume={g}dB[h{i}]")
                    labels.append(f"[h{i}]")
            parts.append(f"[0:a:0]{stereo}[sa]")
            parts.append(f"[sa]{''.join(labels)}amix=inputs={len(labels) + 1}:normalize=0:duration=first:"
                         f"dropout_transition=0,alimiter=limit=0.97[mix]")
            cur, applied = "mix", True
    if cur == "sa":
        if not ln:
            return [], "", False
        parts.append(f"[0:a:0]{stereo}[sa]")
    tail = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=44100" if ln else "anull"
    parts.append(f"[{cur}]{tail}[aout]")
    return inputs, ";".join(parts), applied
