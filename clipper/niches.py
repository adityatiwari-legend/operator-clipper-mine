"""Niche packs: everything that is specific to one kind of clipping (gaming, IRL, podcasts, events, ...) lives in a
small folder instead of in the code.

    niches/<id>/pack.toml     sections [pack] [match] [clip] [layout] [detect] [ai] [seo] [export] [captions]
                              [research] [brain] [senses]   (see niches/gaming/pack.toml for every key)
    niches/<id>/playbook.md   the starter "what is working now" text for that niche

`extends = "<id>"` in [pack] deep-merges the pack over its parent: tables merge key by key, lists and strings
replace. Packs in the user folder (data/niches/, or [niche] user_dir) override built-in packs of the same id.
Live playbooks are data, not code: data/playbooks/<id>.md, seeded from the pack's playbook.md on first use.

Public API: get, exists, list_packs, resolve, research_profiles, playbook_path, seo_for, clip_limits,
keep_together, layout_name, default_id. Hooks for later steps: Pack.brain_weights / Pack.sense_weights /
Pack.detect_weights / Pack.transcript_scan (stored, not used yet).
"""
from __future__ import annotations

import copy
import logging
import re
import threading
import tomllib
from pathlib import Path

log = logging.getLogger("clipper.niches")

ROOT = Path(__file__).resolve().parent.parent
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
FALLBACK_ID = "gaming"
BRAIN_DIMS = ("scroll_stop", "emotion", "surprise", "humor", "clarity", "payoff", "talkability", "shareability", "rewatch")
SENSE_KEYS = ("chat", "loudness", "sound_events", "face", "motion", "speech")
DETECT_KEYS = ("chat", "audio", "discovery")
LAYOUTS_KNOWN = ("stack", "full", "speaker", "action")          # values a pack may name
LAYOUT_TODAY = {"stack": "stack", "full": "crop"}               # pack layout -> layout string that exists today
PLAYBOOK_MIGRATE_MAX = 200_000

# Base layer under every pack: a minimal, generic, non-game pack so that a hand-written pack only needs the keys it
# wants to change. Every pack (also those with extends) is merged over this.
BASE: dict = {
    "pack": {"id": "", "name": "", "description": "", "extends": "", "legacy_playbook": False},
    "match": {"category_regex": "", "title_regex": "", "game_only": False},
    "clip": {"min_seconds": 8, "max_seconds": 90, "target": "8 to 30 seconds"},
    "layout": {"default": "stack"},
    "detect": {"chat": 1.0, "audio": 0.6, "discovery": 0.0, "transcript_scan": False},
    "ai": {
        "persona": "a short-form clipping channel (YouTube Shorts, Instagram Reels, TikTok)",
        "source_kind": "a video", "clips_what": "videos", "person_word": "creator",
        "header": "SOURCE", "person_label": "Creator", "category_label": "Category", "title_label": "Title",
        "link_label": "Link", "transcript_label": "speech, with timestamps",
        "frames_hint": "who is on screen, what is shown, and facial reactions",
        "what_counts": "", "first_look": "", "skip_list": "ads, sponsor reads, intros, dead air, tech issues, hateful content",
        "banger": "a moment people would send to friends: a huge reaction, a jaw-dropping reveal, a perfect line",
        "title_examples": ['a plain statement: "she told him the truth"', 'a question: "did he really say that?"'],
        "premise_examples": ["She tells him the *TRUTH* in front of everyone"],
        "headline_examples": [["When the guest", "says the *quiet* part out loud"]],
        "reaction_examples": ["WAIT", "*LAUGHS*", "NO WAY"],
        "social_caption_example": "this is why you ask the question",
        "description_example": "The moment the whole room went quiet",
        "themes": ["funny", "story", "reveal", "wholesome", "other"],
        "event_examples": ["big_reveal", "first_meeting"],
        "name_examples": [],
        "language_audience": "a global audience", "regional_hashtag": "",
    },
    "seo": {"keyword": "", "match": "", "keyword_note": "this clip is about it", "aliases": [], "hashtags": [], "tags": []},
    "export": {"instagram_hashtags": ["#clips", "#reels"], "keep_hashtag": ""},
    "captions": {"keep_together": []},
    "research": {"seed_queries": [], "topic_keywords": [], "seed_handles": [], "chart_categories": [], "regions": ["US"],
                 "can_make": ""},
    "brain": {k: round(1 / len(BRAIN_DIMS), 4) for k in BRAIN_DIMS},
    "senses": {"chat": 0.2, "loudness": 0.2, "sound_events": 0.15, "face": 0.15, "motion": 0.15, "speech": 0.15},
}

_STR_LISTS = (("ai", "title_examples"), ("ai", "premise_examples"), ("ai", "reaction_examples"), ("ai", "themes"),
              ("ai", "event_examples"), ("ai", "name_examples"), ("seo", "aliases"), ("seo", "hashtags"),
              ("seo", "tags"), ("export", "instagram_hashtags"), ("captions", "keep_together"),
              ("research", "seed_queries"), ("research", "topic_keywords"), ("research", "seed_handles"),
              ("research", "chart_categories"), ("research", "regions"))
_STRS = (("pack", "name"), ("pack", "description"), ("match", "category_regex"), ("match", "title_regex"),
         ("clip", "target"), ("layout", "default"), ("seo", "keyword"), ("seo", "match"), ("export", "keep_hashtag"),
         ("ai", "persona"), ("ai", "what_counts"), ("ai", "first_look"), ("ai", "skip_list"), ("ai", "banger"))


class PackError(ValueError):
    pass


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _validate(d: dict, pid: str) -> dict:
    """Check types, normalise weights. Raises PackError with a readable message."""
    def need(cond, msg):
        if not cond:
            raise PackError(f"{pid}: {msg}")
    for sec, key in _STR_LISTS:
        v = d[sec][key]
        need(isinstance(v, list) and all(isinstance(x, str) for x in v), f"[{sec}] {key} must be a list of text")
    for sec, key in _STRS:
        need(isinstance(d[sec][key], str), f"[{sec}] {key} must be text")
    need(all(isinstance(r, list) and all(isinstance(x, str) for x in r) for r in d["ai"]["headline_examples"]),
         "[ai] headline_examples must be a list of lists of text")
    for sec, key in (("match", "category_regex"), ("match", "title_regex"), ("seo", "match")):
        if d[sec][key]:
            try:
                re.compile(d[sec][key])
            except re.error as e:
                raise PackError(f"{pid}: [{sec}] {key} is not a valid regex ({e})") from e
    c = d["clip"]
    for k in ("min_seconds", "max_seconds"):
        need(isinstance(c[k], (int, float)) and not isinstance(c[k], bool) and c[k] > 0, f"[clip] {k} must be a number above 0")
    need(c["min_seconds"] < c["max_seconds"], "[clip] min_seconds must be smaller than max_seconds")
    for sec, keys in (("brain", BRAIN_DIMS), ("senses", SENSE_KEYS), ("detect", DETECT_KEYS)):
        for k in keys:
            v = d[sec].get(k)
            need(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0, f"[{sec}] {k} must be a number from 0 up")
    for sec in ("brain", "senses"):   # weights are shares: normalise to sum 1.0 (a pack author may type 1.0, 10 or 100)
        keys = BRAIN_DIMS if sec == "brain" else SENSE_KEYS
        tot = sum(float(d[sec][k]) for k in keys)
        need(tot > 0, f"[{sec}] weights must not all be 0")
        d[sec] = {**d[sec], **{k: float(d[sec][k]) / tot for k in keys}}
    need(isinstance(d["detect"].get("transcript_scan"), bool), "[detect] transcript_scan must be true or false")
    th = [t.strip().lower() for t in d["ai"]["themes"] if t.strip()]
    if "other" not in th:
        th.append("other")
    d["ai"]["themes"] = th
    return d


class Pack:
    def __init__(self, pid: str, data: dict, source: str, path: Path):
        self.id, self.data, self.source, self.path = pid, data, source, path

    # ---- accessors
    def sec(self, name: str) -> dict:
        return self.data.get(name) or {}

    def get(self, sec: str, key: str, default=None):
        return self.sec(sec).get(key, default)

    @property
    def name(self) -> str: return self.get("pack", "name") or self.id
    @property
    def description(self) -> str: return self.get("pack", "description", "")
    @property
    def extends(self) -> str: return self.get("pack", "extends", "")
    @property
    def themes(self) -> list[str]: return list(self.get("ai", "themes"))
    @property
    def seo(self) -> dict: return self.sec("seo")
    @property
    def keep_together(self) -> list[str]: return list(self.get("captions", "keep_together", []))
    @property
    def instagram_hashtags(self) -> list[str]: return list(self.get("export", "instagram_hashtags", []))
    @property
    def keep_hashtag(self) -> str: return self.get("export", "keep_hashtag", "")
    @property
    def layout_default(self) -> str: return self.get("layout", "default", "stack")
    @property
    def transcript_scan(self) -> bool: return bool(self.get("detect", "transcript_scan", False))
    @property
    def brain_weights(self) -> dict: return {k: self.get("brain", k, 0.0) for k in BRAIN_DIMS}
    @property
    def sense_weights(self) -> dict: return {k: self.get("senses", k, 0.0) for k in SENSE_KEYS}
    @property
    def detect_weights(self) -> dict: return {k: self.get("detect", k, 0.0) for k in DETECT_KEYS}

    @property
    def playbook_seed(self) -> Path:
        """The pack's own starter playbook file (may not exist for a pack that inherits it)."""
        return self.path.parent / "playbook.md"

    def summary(self) -> dict:
        return {"id": self.id, "name": self.name, "description": self.description, "extends": self.extends,
                "source": self.source, "layout": self.layout_default, "themes": self.themes}


# ---------------------------------------------------------------------------------- loading
_LOCK = threading.Lock()
_CACHE: dict = {}


def _dirs(cfg) -> tuple[Path, Path | None]:
    """(built-in folder, user folder or None)."""
    if cfg is None:
        return ROOT / "niches", None
    root = Path(getattr(cfg, "root", ROOT))
    nc = getattr(cfg, "niche", None)
    custom = str(getattr(nc, "user_dir", "") or "") if nc is not None else ""
    if custom:
        p = Path(custom).expanduser()
        user = p if p.is_absolute() else root / p
    else:
        user = Path(cfg.data_dir) / "niches"
    return root / "niches", user


def _scan(d: Path | None) -> dict[str, Path]:
    out: dict[str, Path] = {}
    if d is None:
        return out
    try:
        for p in sorted(d.glob("*/pack.toml")):
            out[p.parent.name] = p
    except OSError:
        pass
    return out


def _mtime(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return 0


def _build(raw: dict[str, tuple[dict, str, Path]]) -> tuple[dict[str, Pack], dict[str, str]]:
    packs: dict[str, Pack] = {}
    errors: dict[str, str] = {}

    def resolve_chain(pid: str, seen: tuple) -> dict:
        if pid in seen:
            raise PackError(f"{pid}: extends loop ({' -> '.join(seen + (pid,))})")
        if pid not in raw:
            raise PackError(f"extends unknown pack '{pid}'")
        data = raw[pid][0]
        parent = str((data.get("pack") or {}).get("extends") or "").strip()
        base = resolve_chain(parent, seen + (pid,)) if parent else copy.deepcopy(BASE)
        return _merge(base, data)

    for pid, (data, src, path) in raw.items():
        try:
            merged = resolve_chain(pid, ())
            merged["pack"]["id"] = pid
            packs[pid] = Pack(pid, _validate(merged, pid), src, path)
        except PackError as e:
            errors[pid] = str(e)
            log.warning("niche pack %s skipped: %s", pid, e)
    return packs, errors


def load_all(cfg=None) -> tuple[dict[str, Pack], dict[str, str]]:
    """({id: Pack}, {id: error}); cached, reloaded when any pack.toml changes (or appears / disappears)."""
    built, user = _dirs(cfg)
    files: dict[str, tuple[str, Path]] = {}
    for src, d in (("builtin", built), ("user", user)):
        for pid, p in _scan(d).items():
            files[pid] = (src, p)          # the user folder is scanned last: it wins
    sig = tuple(sorted((pid, str(p), _mtime(p)) for pid, (_s, p) in files.items()))
    key = (str(built), str(user))
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == sig:
            return hit[1], hit[2]
        raw: dict = {}
        errors: dict[str, str] = {}
        for pid, (src, p) in files.items():
            if not ID_RE.match(pid):
                errors[pid] = f"{pid}: folder name must be lowercase letters, digits, - or _"
                continue
            try:
                with open(p, "rb") as f:
                    raw[pid] = (tomllib.load(f), src, p)
            except (OSError, tomllib.TOMLDecodeError) as e:
                errors[pid] = f"{pid}: cannot read pack.toml ({e})"
        packs, errs = _build(raw)
        errors.update(errs)
        _CACHE[key] = (sig, packs, errors)
        return packs, errors


def default_id(cfg) -> str:
    nc = getattr(cfg, "niche", None) if cfg is not None else None
    d = str(getattr(nc, "default", "") or "").strip().lower() if nc is not None else ""
    packs, _ = load_all(cfg)
    if d in packs:
        return d
    return FALLBACK_ID if FALLBACK_ID in packs else (next(iter(packs), FALLBACK_ID))


def exists(cfg, niche_id) -> bool:
    packs, _ = load_all(cfg)
    return str(niche_id or "").strip().lower() in packs


def get(cfg, niche_id=None) -> Pack:
    """The pack for `niche_id`; an unknown or empty id gives the default pack (never None)."""
    packs, _ = load_all(cfg)
    nid = str(niche_id or "").strip().lower()
    if nid in packs:
        return packs[nid]
    if not packs:
        raise PackError("no niche packs found (the niches/ folder is missing or empty)")
    return packs[default_id(cfg)]


def list_packs(cfg) -> list[dict]:
    """Summaries of every pack (and a stub with an error for packs that failed to load), sorted by name."""
    packs, errors = load_all(cfg)
    out = [p.summary() for p in packs.values()]
    out += [{"id": pid, "name": pid, "description": "", "extends": "", "source": "broken", "error": err}
            for pid, err in errors.items() if pid not in packs]
    out.sort(key=lambda d: (d.get("source") == "broken", d["name"].lower()))
    return out


# ---------------------------------------------------------------------------------- choosing a niche
def clean_id(v) -> str:
    """'' for none / 'auto'; otherwise the lowercase id text (existence is checked by resolve)."""
    s = str(v or "").strip().lower()
    return "" if s in ("auto", "none", "default") else s


def _depth(packs: dict[str, Pack], pid: str) -> int:
    n, seen = 0, set()
    while packs[pid].extends and packs[pid].extends in packs and pid not in seen:
        seen.add(pid)
        pid = packs[pid].extends
        n += 1
    return n


def _fits_game(pack, game: str) -> bool:
    """False only when the pack is marked game_only, the stream's category is known, and it is another game:
    a GTA 6 pack never judges a World of Warcraft stream. Packs whose regex only helps auto-detection (irl,
    events, podcast) are not game_only and keep their source setting."""
    rx = pack.get("match", "category_regex", "")
    if not (pack.get("match", "game_only", False) and rx and game):
        return True
    return bool(re.search(rx, game))


def _fit(packs, pid: str, game: str) -> str | None:
    """pid itself, or its nearest parent that fits the stream's game (gta6 -> gaming), or None."""
    cur, seen = pid, set()
    while cur in packs and cur not in seen:
        seen.add(cur)
        if _fits_game(packs[cur], game):
            return cur
        cur = packs[cur].extends
    return None


def resolve(cfg, explicit=None, game: str = "", title: str = "", source=None) -> str:
    """Niche id for one clip: the job's explicit niche, then the source's own setting, then the packs' [match]
    regexes against the stream category (then title), then the configured default. Unknown ids are skipped.
    A game-specific pack (source setting or default) is swapped for its parent when the stream reports another
    game, so off-game streams are judged and tagged as general gaming, never as that game."""
    packs, _ = load_all(cfg)
    c = clean_id(explicit)
    if c in packs:
        return c
    c = clean_id(source)
    if c in packs:
        f = _fit(packs, c, game or "")
        if f:
            return f
    order = sorted(packs, key=lambda i: (-_depth(packs, i), i))      # children before their parent
    for field, text in (("category_regex", game), ("title_regex", title)):
        if not text:
            continue
        for pid in order:
            rx = packs[pid].get("match", field, "")
            if rx and re.search(rx, text):
                return pid
    d = default_id(cfg)
    if d in packs:
        f = _fit(packs, d, game or "")
        if f:
            return f
    return d


# ---------------------------------------------------------------------------------- derived settings
def clip_limits(cfg, pack: Pack) -> tuple[float, float]:
    """(min, max) seconds for this niche: the pack narrows the global clip.min/max_seconds, never widens them."""
    glo, ghi = float(cfg.clip.min_seconds), float(cfg.clip.max_seconds)
    lo = max(float(pack.get("clip", "min_seconds", 8)), glo)
    hi = min(float(pack.get("clip", "max_seconds", 90)), ghi)
    if hi <= lo:
        return glo, ghi
    return lo, hi


def layout_name(pack: Pack | None) -> str | None:
    """The layout string that exists today for the pack's default layout, or None (speaker / action / unknown are
    not built yet: callers then behave exactly as before)."""
    return LAYOUT_TODAY.get(pack.layout_default) if pack else None


def keep_together(cfg, niche_id=None) -> list[str]:
    return get(cfg, niche_id).keep_together


def _seo_dict(s: dict, pack_id: str) -> dict:
    return {"keyword": s.get("keyword", ""), "hashtags": list(s.get("hashtags", [])), "tags": list(s.get("tags", [])),
            "aliases": list(s.get("aliases", [])), "note": s.get("keyword_note", ""), "niche": pack_id}


def seo_for(cfg, game: str, title: str, niche_id=None) -> dict | None:
    """Mandatory title keyword + base hashtags / tags for a stream. Order: the user's own [[seo.games]] entries,
    then the chosen pack's [seo] (applies when its match regex hits, or always when it has no regex), then any
    other pack whose [seo] regex hits the stream category / title (so a game stream in a generic pack still gets
    the game's keyword)."""
    def hit(rx: str) -> bool:
        if not rx:
            return False
        try:
            r = re.compile(rx)
        except re.error:
            return False
        return bool((game and r.search(game)) or (title and r.search(title)))

    packs, _ = load_all(cfg)
    for g in list(getattr(getattr(cfg, "seo", None), "games", []) or []):
        if isinstance(g, dict) and hit(g.get("match", "")):
            out = {"keyword": g.get("keyword", ""), "hashtags": list(g.get("hashtags", [])),
                   "tags": list(g.get("tags", [])), "aliases": list(g.get("aliases", [])), "note": "", "niche": ""}
            if out["keyword"]:      # a hand-written entry for a keyword a pack knows: reuse that pack's aliases and note
                nk = re.sub(r"\s+", "", out["keyword"].lower())
                for p in packs.values():
                    if re.sub(r"\s+", "", p.seo.get("keyword", "").lower()) == nk:
                        out["aliases"] = out["aliases"] or list(p.seo.get("aliases", []))
                        out["note"] = p.seo.get("keyword_note", "")
                        break
            return out
    chosen = packs.get(clean_id(niche_id)) or packs.get(default_id(cfg))
    if chosen and chosen.seo.get("keyword"):
        rx = chosen.seo.get("match", "")
        if not rx or hit(rx):
            return _seo_dict(chosen.seo, chosen.id)
    for pid in sorted(packs, key=lambda i: (-_depth(packs, i), i)):
        s = packs[pid].seo
        if s.get("keyword") and hit(s.get("match", "")):
            return _seo_dict(s, pid)
    return None


# ---------------------------------------------------------------------------------- research hook (trend radar)
def _enabled_source_niches(cfg) -> list[str]:
    out = []
    opts = getattr(cfg, "stream_opts", {}) or {}
    for u in getattr(cfg, "streams", []) or []:
        n = clean_id((opts.get(u) or {}).get("niche"))
        if n:
            out.append(n)
    return out


def research_profiles(cfg) -> list[dict]:
    """One dict per niche in use (the default niche plus every niche set on an enabled source). The trend radar
    runs its searches, charts and topic filters from these."""
    packs, _ = load_all(cfg)
    ids = [default_id(cfg)]
    for n in _enabled_source_niches(cfg):
        if n in packs and n not in ids:
            ids.append(n)
    out = []
    for pid in ids:
        p = packs[pid]
        r = p.sec("research")
        out.append({"niche": pid, "name": p.name, "can_make": str(r.get("can_make", "") or ""),
                    "source_kind": str(p.get("ai", "source_kind", "") or ""),
                    "seed_queries": list(r.get("seed_queries", [])),
                    "topic_keywords": list(r.get("topic_keywords", [])), "seed_handles": list(r.get("seed_handles", [])),
                    "chart_categories": list(r.get("chart_categories", [])), "regions": list(r.get("regions", []))})
    return out


# ---------------------------------------------------------------------------------- playbooks
def playbooks_dir(cfg) -> Path:
    return Path(cfg.data_dir) / "playbooks"


def _legacy_file(cfg) -> Path | None:
    name = str(getattr(getattr(cfg, "ai", None), "playbook_file", "") or "")
    if not name:
        return None
    p = Path(name).expanduser()
    return p if p.is_absolute() else Path(cfg.root) / p


def playbook_path(cfg, niche_id=None) -> Path:
    """data/playbooks/<id>.md, created on first use: the legacy project-root playbook (ai.playbook_file) is COPIED
    for the pack that carries `legacy_playbook = true` (the original is left in place); every other pack starts from
    its own playbook.md (else its parent's). Always returns the path, even when there is no seed text."""
    pack = get(cfg, niche_id)
    target = playbooks_dir(cfg) / f"{pack.id}.md"
    if target.exists():
        return target
    seed = None
    if pack.get("pack", "legacy_playbook", False):
        lf = _legacy_file(cfg)
        if lf is not None and lf.is_file():
            seed = lf
    if seed is None:
        packs, _ = load_all(cfg)
        cur, seen = pack, set()
        while cur is not None and cur.id not in seen:
            seen.add(cur.id)
            if cur.playbook_seed.is_file():
                seed = cur.playbook_seed
                break
            cur = packs.get(cur.extends) if cur.extends else None
    if seed is not None:
        try:
            text = seed.read_text(encoding="utf-8")
            if text.strip() and len(text) <= PLAYBOOK_MIGRATE_MAX:
                from .config import write_text_atomic
                write_text_atomic(target, text)
                log.info("playbook for niche %s seeded from %s", pack.id, seed.name)
        except OSError as e:
            log.warning("could not seed playbook for %s: %s", pack.id, e)
    return target


def read_playbook(cfg, niche_id=None) -> str:
    try:
        return playbook_path(cfg, niche_id).read_text(encoding="utf-8")
    except OSError:
        return ""
