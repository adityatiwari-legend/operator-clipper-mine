"""Whisper transcription -> word chunks -> transparent caption PNGs (Pillow)."""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import fonts
from .clean import mask
from .config import find_bin
from .platform_utils import low_priority_cmd, popen_kwargs

log = logging.getLogger("clipper.captions")
YELLOW = (255, 225, 77, 255)
WHITE = (255, 255, 255, 255)
BLACK = (0, 0, 0, 255)
MAX_W = 960
STROKE = 9


def load_font(path: str, size: int):
    """A Pillow font for a config value: "" = the bundled heavy caption font, a role name ("black", "display", "bold",
    "italic") or a path. See clipper/fonts.py for the lookup order (works on macOS, Windows and Linux)."""
    return fonts.load_font(path, size, role="black")


def transcribe(wav: Path, cfg, work: Path, lang: str = "en", timeout: float = 300) -> list[tuple[str, float, float]]:
    """Return [(word, start_s, end_s)]. Empty list on any failure.
    lang != "en" uses the multilingual model; with captions.translate the words come back in English."""
    binary = find_bin(cfg.whisper_bin)
    lang = (lang or "en").lower()
    model = cfg.model if lang == "en" else getattr(cfg, "model_multilingual", "")
    if not binary or not model or not Path(model).exists():
        log.warning("whisper unavailable for lang=%s (bin=%s model=%s)", lang, binary, model)
        return []
    prefix = work / "whisper"
    cmd = [binary, "-m", model, "-t", "3", "-f", str(wav), "-oj", "-ml", "1", "-sow", "-np",
           "-of", str(prefix)]
    if lang != "en":
        cmd += ["-l", lang] + (["-tr"] if getattr(cfg, "translate", True) else [])
    try:
        r = subprocess.run(low_priority_cmd(cmd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **popen_kwargs())
        if r.returncode != 0:
            log.warning("whisper-cli failed (%s): %s", r.returncode, r.stderr[-300:])
            return []
        data = json.loads(Path(f"{prefix}.json").read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("whisper step failed: %s", e)
        return []
    words = []
    for seg in data.get("transcription", []):
        text = seg.get("text", "").strip()
        if not text or re.fullmatch(r"[\[\(<\*♪].*[\]\)>\*♪]?", text) or not re.search(r"\w", text):
            continue
        off = seg["offsets"]
        words.append((text, off["from"] / 1000.0, off["to"] / 1000.0))
    return words


def chunk_words(words, per_chunk: int, gap: float = 0.45):
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= per_chunk or w[1] - cur[-1][2] > gap):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    out = []
    for i, ch in enumerate(chunks):
        start, end = ch[0][1], ch[-1][2]
        nxt = chunks[i + 1][0][1] if i + 1 < len(chunks) else None
        end = max(end, start + 0.35)
        if nxt is not None:
            end = min(end + 0.12, nxt) if nxt > end else end
            if end > nxt:
                end = nxt
        out.append((" ".join(w[0] for w in ch).upper(), start, end))
    return out


def _wrap(draw, text, font):
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if cur and draw.textlength(trial, font=font) + 2 * STROKE > MAX_W:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def render_png(text: str, font, color, out: Path) -> Path:
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    lines = _wrap(probe, text, font)
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.02)
    widths = [probe.textlength(l, font=font) for l in lines]
    pad = STROKE + 6
    w = int(max(widths)) + 2 * pad
    h = lh * len(lines) + 2 * pad
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for i, l in enumerate(lines):
        x = (w - widths[i]) / 2
        d.text((x, pad + i * lh), l, font=font, fill=color, stroke_width=STROKE, stroke_fill=BLACK)
    img.save(out)
    return out


def render_hook_png(text: str, out: Path, font_path: str, size: int = 66, max_w: int = 960) -> tuple[Path, int, int]:
    """The hook statement: black heavy text on a white rounded box (the look most clip pages use)."""
    font = load_font(font_path, size)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if probe.textlength(t, font=font) <= max_w - 56 or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lines = lines[:2]
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.0)
    widths = [probe.textlength(l, font=font) for l in lines]
    padx, pady = 28, 18
    w = int(max(widths)) + 2 * padx
    h = lh * len(lines) + 2 * pady
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=22, fill=(255, 255, 255, 250))
    for i, l in enumerate(lines):
        d.text(((w - widths[i]) / 2, pady + i * lh - 2), l, font=font, fill=(0, 0, 0, 255))
    img.save(out)
    return out, w, h


RED = (228, 0, 43, 255)
BOLD_FONT = "bold"      # font roles, resolved by clipper/fonts.py


def parse_marked(text: str, keep_together=()) -> list[tuple[str, bool]]:
    """'Speed starts *STEALING* now' -> [(word, highlighted)]. Markers may span several words."""
    out, on = [], False
    for tok in str(text or "").split():
        parts = re.split(r"(\*)", tok)
        buf = ""
        flag_for_word = on
        for p_ in parts:
            if p_ == "*":
                if buf:
                    out.append((buf, flag_for_word or on))
                    buf = ""
                on = not on
                flag_for_word = on
            else:
                buf += p_
        if buf:
            out.append((buf, flag_for_word or on))
    return _keep_together(out, keep_together)


def _keep_together(words: list[tuple[str, bool]], phrases) -> list[tuple[str, bool]]:
    """Join the words of each phrase (the niche pack's [captions] keep_together, e.g. a game name) into one
    unbreakable word (joined with a no-break space) so the line wrapping never splits it. Case-insensitive; the last
    word may carry trailing punctuation."""
    pl = sorted((p.split() for p in (phrases or []) if p and len(p.split()) > 1), key=len, reverse=True)
    if not pl:
        return words
    merged: list[tuple[str, bool]] = []
    i = 0
    while i < len(words):
        for toks in pl:
            n = len(toks)
            seg = words[i:i + n]
            if len(seg) == n and all(seg[k][0].lower() == toks[k].lower() for k in range(n - 1)) and \
                    re.fullmatch(re.escape(toks[-1]) + r"\W*", seg[-1][0], re.I):
                merged.append(("\u00a0".join(w for w, _ in seg), any(h for _, h in seg)))
                i += n
                break
        else:
            merged.append(words[i])
            i += 1
    return merged


def _wrap_marked(draw, words, font, max_w: int, max_lines: int):
    """Greedy wrap of [(word, hl)] into lines of [(word, hl)]; the last line absorbs overflow."""
    space = draw.textlength(" ", font=font)
    lines, cur, cw = [], [], 0.0
    for w, hl in words:
        ww = draw.textlength(w, font=font)
        if cur and cw + space + ww > max_w and len(lines) < max_lines - 1:
            lines.append(cur)
            cur, cw = [], 0.0
        cw = cw + (space if cur else 0) + ww
        cur.append((w, hl))
    if cur:
        lines.append(cur)
    return lines


def _line_width(draw, line, font):
    space = draw.textlength(" ", font=font)
    return sum(draw.textlength(w, font=font) for w, _ in line) + space * max(0, len(line) - 1)


def _draw_line(d, x, y, line, font, base, hl, **kw):
    space = d.textlength(" ", font=font)
    for w, h in line:
        d.text((x, y), w, font=font, fill=hl if h else base, **kw)
        x += d.textlength(w, font=font) + space


def render_premise_png(text: str, out: Path, font_path: str, size: int = 60, max_w: int = 960,
                       keep_together=()) -> tuple[Path, int, int]:
    """The premise line: white rounded box, black heavy text, *marked* words in red, max 3 lines, centred."""
    words = parse_marked(text, keep_together)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    padx, pady = 30, 20
    while True:
        font = load_font(font_path, size)
        lines = _wrap_marked(probe, words, font, max_w - 2 * padx, 3)
        widest = max(_line_width(probe, l, font) for l in lines) if lines else 10
        if (widest <= max_w - 2 * padx + 1 and len(lines) <= 3) or size <= 36:
            break
        size -= 4
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.0)
    w = int(min(max_w, widest + 2 * padx))
    h = lh * len(lines) + 2 * pady
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=24, fill=(255, 255, 255, 250))
    for i, l in enumerate(lines):
        _draw_line(d, (w - _line_width(probe, l, font)) / 2, pady + i * lh - 2, l, font, (0, 0, 0, 255), RED)
    img.save(out)
    return out, w, h


def render_headline_png(lines, out: Path, size: int = 64, max_w: int = 1000,
                        font_path: str = "", keep_together=()) -> tuple[Path, int, int]:
    """Headline above the clip on the black canvas: white bold text, *marked* words red, soft shadow, max 3 lines."""
    from PIL import ImageFilter
    if isinstance(lines, str):
        lines = [lines]
    words = parse_marked(" ".join(str(l) for l in lines), keep_together)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    pad = 24
    while True:
        font = load_font(BOLD_FONT, size)
        rows = _wrap_marked(probe, words, font, max_w - 2 * pad, 3)
        widest = max(_line_width(probe, r, font) for r in rows) if rows else 10
        if (widest <= max_w - 2 * pad + 1 and len(rows) <= 3) or size <= 36:
            break
        size -= 4
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.08)
    w = int(min(max_w, widest + 2 * pad))
    h = lh * len(rows) + 2 * pad
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for i, r in enumerate(rows):
        x, y = (w - _line_width(probe, r, font)) / 2, pad + i * lh
        _draw_line(sd, x + 2, y + 4, r, font, (0, 0, 0, 200), (0, 0, 0, 200))
        _draw_line(d, x, y, r, font, (255, 255, 255, 255), RED)
    shadow = shadow.filter(ImageFilter.GaussianBlur(5))
    shadow.alpha_composite(img)
    shadow.save(out)
    return out, w, h


def render_watermark_png(text: str, out: Path, size: int = 30) -> tuple[Path, int, int]:
    font = load_font(BOLD_FONT, size)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tw = int(probe.textlength(text, font=font))
    asc, desc = font.getmetrics()
    img = Image.new("RGBA", (tw + 12, asc + desc + 8), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((6, 4), text, font=font, fill=(255, 255, 255, 140), stroke_width=1, stroke_fill=(0, 0, 0, 110))
    img.save(out)
    return out, img.size[0], img.size[1]


MEME_FONT = "italic"


def render_meme_png(lines: list[str], out: Path, size: int = 84, max_w: int = 960,
                    max_h: int = 560) -> tuple[Path, int, int]:
    """Meme-page text block: white italic lines on transparent, left aligned, '> ' lines get a hanging indent."""
    while True:
        font = load_font(MEME_FONT, size)
        probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        rows = []  # (text, x_offset)
        for raw in lines:
            raw = raw.strip()
            prefix = "> " if raw.startswith(">") else ""
            body = raw[1:].strip() if prefix else raw
            indent = probe.textlength(prefix, font=font) if prefix else 0
            cur, first = "", True
            for w in body.split():
                t = f"{cur} {w}".strip()
                avail = max_w - (0 if first else indent) - (indent if first and prefix else 0)
                if probe.textlength(t, font=font) <= avail or not cur:
                    cur = t
                else:
                    rows.append(((prefix + cur) if first else cur, 0 if first else indent))
                    cur, first = w, False
            if cur:
                rows.append(((prefix + cur) if first else cur, 0 if first else indent))
        asc, desc = font.getmetrics()
        lh = int((asc + desc) * 1.08)
        h = lh * len(rows) + 10
        if h <= max_h or size <= 52:
            break
        size -= 6
    w = int(max(probe.textlength(t, font=font) + x for t, x in rows)) + 10 if rows else 10
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for i, (t, x) in enumerate(rows):
        d.text((x, i * lh), t, font=font, fill=(255, 255, 255, 255))
    img.save(out)
    return out, w, h


def reaction_captions(reactions, work: Path, cfg, clip_dur: float | None = None,
                      show: float = 1.2) -> list[tuple[Path, float, float]]:
    """Reactions [{"t": clip seconds, "text": ...}] -> [(png, start, end)] in the big caption style.
    Each is shown from t for `show` s, cut at the next reaction and at the clip end. Never raises."""
    try:
        items = sorted((r for r in (reactions or []) if str(r.get("text", "")).strip()), key=lambda r: r["t"])
        if not items:
            return []
        font = load_font(cfg.font, cfg.font_size)
        res = []
        for i, r in enumerate(items):
            s_ = max(0.0, float(r["t"]))
            e_ = s_ + show
            if i + 1 < len(items):
                e_ = min(e_, float(items[i + 1]["t"]))
            if clip_dur is not None:
                e_ = min(e_, clip_dur)
            if e_ - s_ < 0.15:
                continue
            raw = str(r["text"])
            marked = raw.count("*") == 2 and raw.startswith("*") and raw.endswith("*")   # *LAUGHS* = highlighted beat
            text = raw.strip("*") if marked else raw
            png = render_png(text, font, YELLOW if marked else WHITE, work / f"react_{i:02d}.png")
            res.append((png, s_, e_))
        log.info("reaction captions: %d", len(res))
        return res
    except Exception as e:
        log.warning("reaction captions failed: %s", e)
        return []


def captions_from_words(words, work: Path, cfg) -> list[tuple[Path, float, float]]:
    """Words [(text, start, end)] (already shifted to clip time) -> [(png, start, end)]. Never raises."""
    try:
        if not words:
            return []
        font = load_font(cfg.font, cfg.font_size)
        res = []
        for i, (text, s, e) in enumerate(chunk_words(words, cfg.words_per_chunk)):
            png = render_png(mask(text), font, YELLOW if i % 2 else WHITE, work / f"cap_{i:03d}.png")
            res.append((png, s, e))
        log.info("captions: %d words, %d chunks", len(words), len(res))
        return res
    except Exception as e:
        log.warning("captions failed: %s", e)
        return []


def make_captions(wav: Path, work: Path, cfg, lang: str = "en") -> list[tuple[Path, float, float]]:
    """Never raises. Returns [(png, start, end)] relative to the wav start."""
    try:
        words = transcribe(wav, cfg, work, lang)
        if not words:
            log.warning("no speech found, rendering without captions")
            return []
        font = load_font(cfg.font, cfg.font_size)
        res = []
        for i, (text, s, e) in enumerate(chunk_words(words, cfg.words_per_chunk)):
            png = render_png(mask(text), font, YELLOW if i % 2 else WHITE, work / f"cap_{i:03d}.png")
            res.append((png, s, e))
        log.info("captions: %d words, %d chunks", len(words), len(res))
        return res
    except Exception as e:
        log.warning("captions failed: %s", e)
        return []
