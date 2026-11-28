"""Burned-in text watermark applied AT POST TIME, per account. The master clip.mp4 is never touched: path_for() renders
a cached copy under <clip dir>/wm/ and the poster uploads that instead.

Settings: [watermark] in config.toml (enabled, text, style, opacity, size) with a per-account override
(account["watermark"] = {"enabled": bool, "text": str}).
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
from pathlib import Path

from PIL import Image, ImageDraw

from . import captions as caps
from . import cutter
from . import platform_utils as pu

log = logging.getLogger("clipper.watermark")

FONT_PX = {"small": 34, "medium": 42, "large": 52}   # for a 1080 wide frame

# Where things sit in the 1080x1920 frame (clipper/cutter.py build_filter, clipper/captions.py):
#   stack:    facecam 560..780 px tall on top, gameplay below; the hook/premise text is centred ON the seam
#             (y = top_h, about 430..910 for a 3 line premise); captions centred at top_h + 0.7*(1920-top_h) = 1500..1590
#   crop:     captions at y 1344;  blur: captions at 1510, hook near y 300
#   headline: headline text ends at y 660, 16:9 video 700..1308, captions at 1208;  meme: text block 120..710, captions 1528
# So the free band for a watermark is roughly y 930..1250 (below every hook, above the crop/blur/stack captions).
# Final numbers: centre of that band = 0.58*H = 1114.
#   drift  centre 0.58*H, swinging +-0.05*H (1018..1210 for the middle of the text, text is ~50 px tall), x +-0.20*W
#   center fixed at 0.58*H
#   low    fixed at 0.64*H = 1229: the lowest spot that still clears the crop captions (1344 -/+ ~75) and stays in
#          the YouTube/Instagram safe area (the bottom 20% holds the platform UI and caption bars).
_OVERLAY = {
    "drift": ("(W-w)/2+W*0.20*sin(2*PI*t/17)", "H*0.58-h/2+H*0.05*sin(2*PI*t/11+1)"),
    "center": ("(W-w)/2", "H*0.58-h/2"),
    "low": ("(W-w)/2", "H*0.64-h/2"),
}

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def text_for(cfg, acct: dict | None) -> str | None:
    """The watermark text for this account, or None when watermarking is off for it."""
    if not getattr(cfg.watermark, "enabled", False):
        return None
    return preview_text(cfg, acct)


def preview_text(cfg, acct: dict | None) -> str | None:
    """What this account would show (ignores the global on/off). Order: the account's own text, the text set for
    its platform, its handle, the default text, its name. Explicit choices beat the automatic handle; the handle
    beats the shared default so one page's name never lands on another platform's page."""
    ov = (acct or {}).get("watermark") if acct else None
    ov = ov if isinstance(ov, dict) else {}
    if ov.get("enabled", True) is False:
        return None
    a = acct or {}
    handle = str(a.get("handle") or "").strip()
    if handle and not handle.startswith("@"):
        handle = "@" + handle
    plat = str(a.get("platform") or "")
    per_plat = getattr(cfg.watermark, f"{plat}_text", "") if plat in ("youtube", "instagram") else ""
    for t in (ov.get("text"), per_plat, handle, getattr(cfg.watermark, "text", ""), a.get("name")):
        t = " ".join(str(t or "").split())
        if t:
            return t[:40]
    return None


def render_png(text: str, out: Path, size_key: str = "medium", opacity: float = 0.25):
    """White text with a thin dark outline on a transparent canvas. Returns (path, w, h)."""
    px = FONT_PX.get(size_key, FONT_PX["medium"])
    op = min(max(float(opacity), 0.0), 1.0)
    font = caps.load_font(caps.BOLD_FONT, px)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    l, t, r, b = probe.textbbox((0, 0), text, font=font, stroke_width=2)
    pad = 8
    w, h = (r - l) + 2 * pad, (b - t) + 2 * pad
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((pad - l, pad - t), text, font=font, fill=(255, 255, 255, round(op * 255)),
                             stroke_width=2, stroke_fill=(0, 0, 0, round(op * 0.55 * 255)))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out, w, h


def overlay_xy(style: str) -> tuple[str, str]:
    return _OVERLAY.get(style, _OVERLAY["drift"])


def apply(cfg, src: Path, text: str, out: Path) -> Path:
    src, out = Path(src), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part.mp4")
    png, _, _ = render_png(text, out.with_name(out.stem + ".png"), str(cfg.watermark.size), float(cfg.watermark.opacity))
    x, y = overlay_xy(str(cfg.watermark.style))
    flt = f"[0:v][1:v]overlay=x='{x}':y='{y}':shortest=1:format=auto[v]"

    def build(use_hw: bool) -> list:
        cmd = [cutter.FFMPEG(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(src), "-loop", "1", "-i", str(png), "-filter_complex", flt, "-map", "[v]", "-map", "0:a:0?",
               "-c:a", "copy"]
        cmd += pu.video_encoder_args(cfg, use_hw)
        return cmd + ["-movflags", "+faststart", str(tmp)]

    try:
        with cutter.RENDER_SLOTS:
            r = pu.run_encode(cfg, build, "watermark render")   # hardware encoder first, libx264 retry
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg watermark failed: {r.stderr[-800:]}")
        pu.replace_file(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
        png.unlink(missing_ok=True)
    return out


def path_for(cfg, clip: dict, acct: dict | None) -> Path:
    """The file to upload for this clip on this account: the clean master, or a cached watermarked copy."""
    src = Path(clip["path"])
    text = text_for(cfg, acct)
    if text is None:
        return src
    st = src.stat()
    w = cfg.watermark
    key = f"{text}|{w.style}|{w.opacity}|{w.size}|{st.st_size}|{st.st_mtime_ns}"
    out = src.parent / "wm" / f"{hashlib.sha1(key.encode()).hexdigest()[:16]}.mp4"
    with _locks_guard:
        lock = _locks.setdefault(str(out), threading.Lock())
    with lock:
        if not out.exists():
            apply(cfg, src, text, out)
    return out
