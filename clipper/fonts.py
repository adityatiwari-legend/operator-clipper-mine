"""Font lookup that works on macOS, Windows and Linux.

Order for every request: the configured value (when it is a path that exists) -> the font bundled in assets/fonts
(SIL Open Font License, see the *-OFL.txt files there) -> an operating system font -> Pillow's built-in default.

Roles (what the old code asked Arial / Impact for):
  black    heavy caption face            bundled Archivo Black   (was Arial Black)
  display  condensed headline face       bundled Anton           (was Impact)
  bold     bold UI-ish text              bundled Lato Black      (was Arial Bold; Black matches its weight)
  italic   meme caption text             bundled Lato Bold Italic (was Arial Italic)
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("clipper.fonts")

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

BUNDLED = {"black": "ArchivoBlack-Regular.ttf", "display": "Anton-Regular.ttf", "bold": "Lato-Black.ttf",
           "italic": "Lato-BoldItalic.ttf"}
# roles to try, in order, when the role's own files are all missing
_ROLE_FALLBACK = {"black": ("display", "bold"), "display": ("black", "bold"), "bold": ("black",), "italic": ("bold",)}

_MAC_DIR = "/System/Library/Fonts/Supplemental/"
_OS_FILES = {   # role -> {platform key -> file names}
    "black": {"mac": ["Arial Black.ttf"], "win": ["ariblk.ttf"], "lin": ["DejaVuSans-Bold.ttf"]},
    "display": {"mac": ["Impact.ttf"], "win": ["impact.ttf"], "lin": ["DejaVuSans-Bold.ttf"]},
    "bold": {"mac": ["Arial Bold.ttf"], "win": ["arialbd.ttf"], "lin": ["DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"]},
    "italic": {"mac": ["Arial Italic.ttf"], "win": ["ariali.ttf"], "lin": ["DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf"]},
}
_LINUX_DIRS = ["/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/", "/usr/share/fonts/TTF/",
               "/usr/share/fonts/truetype/liberation/", "/usr/share/fonts/liberation/"]


def _exists(p) -> bool:
    try:
        return Path(p).is_file()
    except OSError:
        return False


def _plat() -> str:
    if sys.platform == "darwin":
        return "mac"
    if sys.platform.startswith("win"):
        return "win"
    return "lin"


def _os_dirs(plat: str) -> list[str]:
    if plat == "mac":
        return [_MAC_DIR, "/System/Library/Fonts/", "/Library/Fonts/", os.path.expanduser("~/Library/Fonts/")]
    if plat == "win":
        win = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "C:\\Windows"
        out = [win.rstrip("\\/") + "\\Fonts\\"]
        la = os.environ.get("LOCALAPPDATA")
        if la:
            out.append(la.rstrip("\\/") + "\\Microsoft\\Windows\\Fonts\\")
        return out
    return list(_LINUX_DIRS)


def bundled_path(role: str) -> str:
    return str(FONTS_DIR / BUNDLED[role])


def os_candidates(role: str) -> list[str]:
    """OS font paths for a role on the current platform (plus bare file names, which Pillow also searches for)."""
    plat = _plat()
    names = _OS_FILES[role][plat]
    out = [d + n for d in _os_dirs(plat) for n in names]
    if plat == "mac":
        out.append("/System/Library/Fonts/Helvetica.ttc")
    return out + (names if plat != "mac" else [])


def candidates(role: str, configured: str = "") -> list[str]:
    """Every path worth trying for `role`, in priority order."""
    out: list[str] = []
    if configured and configured not in BUNDLED:
        out.append(os.path.expanduser(str(configured)))
    out.append(bundled_path(role))
    out += os_candidates(role)
    for alt in _ROLE_FALLBACK.get(role, ()):
        out.append(bundled_path(alt))
    return out


def resolve(role: str = "black", configured: str = "") -> str | None:
    """First existing font file for the role, or None (then use Pillow's default)."""
    if role not in BUNDLED:
        role = "black"
    for c in candidates(role, configured):
        if (os.path.isabs(c) or c.startswith(("/", "\\"))) and _exists(c):
            return c
    for c in candidates(role, configured):     # bare names: let Pillow search the system font folders
        if not os.path.isabs(c) and "/" not in c and "\\" not in c:
            try:
                from PIL import ImageFont
                ImageFont.truetype(c, 12)
                return c
            except OSError:
                continue
    return None


def load_font(spec: str = "", size: int = 40, role: str = "black"):
    """A Pillow font. `spec` is a config value: "" (use the role's bundled font), a role name ("black", "display",
    "bold", "italic") or a path to a .ttf/.otf/.ttc (used when it exists, else the role's fallbacks)."""
    from PIL import ImageFont
    spec = str(spec or "").strip()
    if spec in BUNDLED:
        role, spec = spec, ""
    path = resolve(role, spec)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError as e:
            log.warning("font %s unusable (%s)", path, e)
    log.warning("no %s font found, using Pillow default", role)
    return ImageFont.load_default(size)
