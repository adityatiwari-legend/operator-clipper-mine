"""Export clips for manual posting to Instagram Reels / TikTok / Facebook: mp4 + caption text files.

Never touches the DB (read only).
"""
from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

CAPTION_MAX = 2200
MAX_TAGS = 5
_URL_RE = re.compile(r"https?://\S+")


def _parse_description(desc: str) -> tuple[str, str, list[str]]:
    """-> (first human line, credit url, hashtags in order)."""
    lines = [ln.strip() for ln in (desc or "").splitlines()]
    first = next((ln for ln in lines if ln and not ln.startswith("#") and not re.match(r"watch .*(live|full stream)", ln, re.I)), "")
    url = ""
    for ln in lines:
        if re.match(r"watch .*(live|full stream)", ln, re.I):
            m = _URL_RE.search(ln)
            if m:
                url = m.group(0).rstrip(".,)")
                break
    tags: list[str] = []
    for ln in lines:
        if ln.startswith("#"):
            for t in ln.split():
                if re.fullmatch(r"#\w+", t):
                    tags.append(t)
    return first, url, tags


def _ai_social(clip: dict) -> str:
    import json
    try:
        line = str((json.loads(clip.get("ai_json") or "{}") or {}).get("social_caption") or "").strip()
    except (ValueError, AttributeError):
        return ""
    from .ai import strip_promo
    return re.sub(r"\s+", " ", re.sub(r"(https?://|www\.)\S+", "", strip_promo(line))).strip()


def _clip_pack(clip: dict, cfg=None):
    """The niche pack of a clip: its stored niche (column, else the id in ai_json), else the default niche."""
    import json
    from . import niches
    nid = str(clip.get("niche") or "").strip()
    if not nid:
        try:
            nid = str((json.loads(clip.get("ai_json") or "{}") or {}).get("niche") or "")
        except (ValueError, AttributeError):
            nid = ""
    return niches.get(cfg, nid)


def _social_from_ai(clip: dict, line: str, cfg=None) -> str:
    """AI social caption line + 3 to 5 hashtags (no credit link) (the niche's base hashtags + streamer tag, never #shorts)."""
    _first, url, _tags = _parse_description(clip.get("description") or "")
    who = clip.get("display_name") or clip.get("channel") or ""
    tags = list(_clip_pack(clip, cfg).instagram_hashtags)
    st = re.sub(r"[^A-Za-z0-9]", "", who).lower()
    if st and "#" + st not in tags:
        tags.append("#" + st)
    parts = [line]
    parts.append(" ".join(tags[:MAX_TAGS]))
    return "\n\n".join(parts)[:CAPTION_MAX]


def social_caption(clip: dict, cfg=None) -> str:
    """Instagram / TikTok caption for a clip. `cfg` lets the niche's hashtags come from the user's own pack folder."""
    line = _ai_social(clip)
    if line:
        return _social_from_ai(clip, line, cfg)
    title = " ".join((clip.get("title") or "").split())
    first, url, tags = _parse_description(clip.get("description") or "")
    # shorts is a YouTube thing: swap for reels, dedupe case-insensitively
    seen, norm = set(), []
    for t in tags:
        if t.lower() == "#shorts":
            t = "#reels"
        if t.lower() not in seen:
            seen.add(t.lower())
            norm.append(t)
    kh = _clip_pack(clip, cfg).keep_hashtag.lower()
    keep = [t for t in norm if kh and t.lower() == kh]
    for t in norm:
        if len(keep) >= MAX_TAGS:
            break
        if t not in keep:
            keep.append(t)
    keep.sort(key=lambda t: norm.index(t))  # restore original order
    parts = [title]
    if first and first.strip().lower() != title.lower():
        parts.append(first)
    who = clip.get("display_name") or clip.get("channel") or ""
    if keep:
        parts.append(" ".join(keep))
    out = "\n\n".join(parts)
    if len(out) > CAPTION_MAX:  # trim the long description line first, keep the tags
        over = len(out) - CAPTION_MAX
        if first and first in out:
            out = out.replace(first, first[:max(0, len(first) - over - 1)].rstrip() + "…", 1)
        out = out[:CAPTION_MAX]
    return out


def _slug(s: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower().encode("ascii", "ignore").decode()).strip("-")
    return s[:n].strip("-") or "clip"


def clip_filename(clip: dict, index: int | None = None) -> str:
    """Base name (no extension): [NN-]<display_name or channel>-<title slug>. Used by export and the download link."""
    who = _slug(clip.get("display_name") or clip.get("channel") or "clip", 24)
    base = f"{who}-{_slug(clip.get('title') or '')}"
    return f"{index:02d}-{base}" if index is not None else base


def default_dest() -> Path:
    return Path.home() / "Downloads" / "Operator Clipper exports" / time.strftime("%Y-%m-%d")


def export_clips(cfg, store, ids: list[str] | None, dest: Path | None = None) -> list[Path]:
    if ids is None:
        min_score = float(cfg.youtube.min_score_autopost)
        clips = [c for c in store.list("pending") if float(c.get("score") or 0) >= min_score]
        clips.sort(key=lambda c: -float(c.get("score") or 0))
    else:
        clips = [c for c in (store.get(i) for i in ids) if c]
    dest = Path(dest) if dest else default_dest()
    out: list[Path] = []
    n = 0
    for c in clips:
        src = Path(c.get("path") or "")
        if not src.is_file():
            continue
        if n == 0:
            dest.mkdir(parents=True, exist_ok=True)
        n += 1
        mp4 = dest / (clip_filename(c, n) + ".mp4")
        shutil.copy2(src, mp4)
        mp4.with_suffix(".txt").write_text(social_caption(c, cfg) + "\n", encoding="utf-8")
        out.append(mp4)
    return out
