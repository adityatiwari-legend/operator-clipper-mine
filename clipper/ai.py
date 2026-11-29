"""AI moment analysis (Claude Code CLI, headless), output validation, and the heuristic fallback."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .recorder import _register
from .clean import strip_profanity, mask

log = logging.getLogger("clipper.ai")
PROMPT_BUDGET = 12000
EMOJI_RX = re.compile("[\U0001F300-\U0001FAFF☀-➿\U0001F000-\U0001F2FF⭐⬆↔-↪]")


# ---------------------------------------------------------------------------------- timeline / prompt
def words_to_chunks(words, gap: float = 0.8, max_len: float = 4.0) -> list[tuple[float, float, str]]:
    """[(start, end, text)] phrases from word timings (word list: (text, start, end) in window seconds)."""
    chunks, cur = [], []
    for w in words:
        if cur and (w[1] - cur[-1][2] > gap or w[2] - cur[0][1] > max_len or re.search(r"[.?!]$", cur[-1][0])):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return [(c[0][1], c[-1][2], " ".join(x[0] for x in c)) for c in chunks]


PLAYBOOK_MAX = 3500


def load_playbook(cfg, niche=None) -> str:
    """The niche's editable playbook (data/playbooks/<niche>.md, see niches.playbook_path), read fresh on every call.
    Returns a ready prompt block ('' when missing/empty)."""
    from . import niches
    try:
        text = niches.playbook_path(cfg, niche).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > PLAYBOOK_MAX:
        text = text[:PLAYBOOK_MAX].rsplit("\n", 1)[0]
    return ("\nCURRENT PLAYBOOK (what is getting views right now, refreshed daily from real data; follow it over the "
            "generic guidance below when they conflict, but never over the safety and policy rules):\n"
            + text + "\n")


def _pack(ctx: dict, cfg):
    """The niche pack for this clip (ctx["niche"]; missing or unknown = the configured default niche)."""
    from . import niches
    return niches.get(cfg, ctx.get("niche"))


def _limits(cfg, pack) -> tuple[float, float]:
    """Min and max clip seconds for this niche (the pack narrows the global clip.min_seconds / max_seconds)."""
    from . import niches
    return niches.clip_limits(cfg, pack)


def _quoted(items) -> str:
    return ", ".join(f'"{x}"' for x in items)


def build_prompt(ctx: dict, cfg) -> str:
    pack = _pack(ctx, cfg)
    A = pack.sec("ai")
    lo, hi = _limits(cfg, pack)
    kw = ctx.get("seo") or {}
    kw_label = kw.get("keyword") or pack.seo.get("keyword", "")
    person = A["person_word"]
    wlen = ctx["window_len"]
    tl = list(ctx.get("timeline", []))
    chunks = words_to_chunks(ctx.get("words", []))

    def tl_line(r):
        s = f"t={r['t']:.0f} chat={r['count']} uniq={r['users']}"
        if r.get("top"):
            s += " top=" + ",".join(f"{t}x{n}" for t, n in r["top"][:3])
        if r.get("samples"):
            s += " | " + " / ".join(m[:60].replace("\n", " ") for m in r["samples"][:3])
        if r.get("audio_z") is not None:
            s += f" audio_z={r['audio_z']:.1f}"
        return s

    def tr_line(ch):
        return f"[{ch[0]:.1f}-{ch[1]:.1f}] {ch[2]}"

    tl_lines = [tl_line(r) for r in tl]
    tr_lines = [tr_line(x) for x in chunks]
    # stay inside the prompt budget: drop quiet timeline rows first, then thin the transcript
    while sum(len(x) + 1 for x in tl_lines + tr_lines) > PROMPT_BUDGET and len(tl_lines) > 6:
        quiet = min(range(len(tl)), key=lambda i: (tl[i]["count"], i)) if len(tl) == len(tl_lines) else 0
        tl.pop(quiet)
        tl_lines = [tl_line(r) for r in tl]
    if sum(len(x) + 1 for x in tl_lines + tr_lines) > PROMPT_BUDGET:
        keep = max(10, int(len(tr_lines) * (PROMPT_BUDGET - sum(len(x) + 1 for x in tl_lines)) /
                           max(1, sum(len(x) + 1 for x in tr_lines))))
        step = len(tr_lines) / keep
        tr_lines = [tr_lines[int(i * step)] for i in range(keep)]

    spike = ctx["spike"]
    src_line = {"chat": "chat spike", "audio": "loud audio (no chat available)",
                "discovery": "no spike: periodic first-look check (chat was calm)",
                "senses": "attention peak (" + (", ".join(spike.get("why") or []) or "laughter, face shock...") + ")",
                "sound": "sound event (" + (", ".join(spike.get("why") or []) or "laughter, scream or crowd") + ")",
                "transcript": "transcript scan: a self-contained story or take found by reading what is said",
                }.get(spike.get("source"), "chat spike")
    frames = ctx.get("frames") or []
    frames_block = ""
    fl = ctx.get("frames_layout")
    if frames and fl and fl.get("overview") is not None:
        frames_block = ("\n\nVIDEO FRAMES (the attached image is ONE composite of the video. TOP: overview frames spread across the window, left to right, "
                        "top to bottom: " + ", ".join(f"t={t:.0f}s" for t in fl["overview"])
                        + f". Under the red label row \"BURST around t={fl.get('anchor', 0)}\": a burst of {len(fl.get('burst') or [])} frames "
                        "half a second apart, so you can see the reaction happen: "
                        + ", ".join(f"t={t:.1f}s" for t in fl.get("burst") or [])
                        + f"). Every tile is labelled with its window time. Use it to see what is on screen: {A['frames_hint']}. "
                        "Never describe anything you cannot see or read.")
    elif frames:
        frames_block = ("\n\nVIDEO FRAMES (the attached image is a contact sheet of the stream, left to right, top to bottom; "
                        "each frame is labelled with its time in window seconds: "
                        + ", ".join(f"t={t:.0f}s" for t in frames)
                        + f"). Use it to see what is on screen: {A['frames_hint']}. Never describe anything you cannot see or read.")
    senses_block = ""
    if ctx.get("senses_lines") is not None:
        pk = ctx.get("senses_peak")
        senses_block = ("\n\nSENSES (what the clipper heard and saw, per second, window times. These are machine signals and can be wrong: "
                        "when they disagree with the frames or the transcript, the frames and the transcript win)\n"
                        + ("\n".join(ctx["senses_lines"]) or "(nothing notable detected)")
                        + (f"\nStrongest attention peak: t={pk:.0f}." if pk is not None else ""))
    launch = ""
    if A["what_counts"]:
        launch += f"\n\nWHAT COUNTS AS POSTABLE HERE: {A['what_counts']}"
    if getattr(cfg.ai, "launch_mode", False) and A["first_look"]:
        launch += "\n\n" + A["first_look"]
    if spike.get("source") == "discovery":
        launch += ("\nThis window was sampled without a chat spike: post it only if the frames or transcript show something "
                   "genuinely new or interesting to look at; otherwise post=false.")
    must = ""
    if kw.get("keyword"):
        note = kw.get("note") or pack.seo.get("keyword_note") or "this clip is about it"
        must = (f'KEYWORD: "{kw["keyword"]}" ({note}). Work it into the title naturally (anywhere, '
                f'not always first), or if it does not fit, end the title with {kw["hashtags"][0]}. '
                f'Base hashtags: {" ".join(kw["hashtags"])}. Base tags: {", ".join(kw["tags"])}.')
    recent_titles = [t for t in (ctx.get("recent_titles") or []) if t][:10]
    recent_block = ("Recent titles on the channel (do not copy their wording or structure; make this one feel different):\n"
                    + "\n".join(f"  - {t}" for t in recent_titles)) if recent_titles else ""
    lang = (ctx.get("lang") or "en").lower()
    lang_note = ""
    if lang != "en":
        lname = {"hi": "Hindi / Hinglish", "ur": "Urdu", "bn": "Bengali", "ta": "Tamil", "te": "Telugu",
                 "mr": "Marathi", "es": "Spanish", "pt": "Portuguese"}.get(lang, lang)
        lang_note = (f"\n- Spoken language: {lname}. The transcript is Whisper's automatic English translation, so "
                     f"wording can be rough; judge the moment from meaning, chat and audio, never quote it as exact words. "
                     f"Chat may be in {lname} or romanised. Write the title and description in English for "
                     f"{A['language_audience']}; the {person}'s well known name and one widely used word from their language "
                     f"(for example \"bhai\") are fine."
                     + (f" Add one regional hashtag such as {A['regional_hashtag']} when it fits." if A["regional_hashtag"] else ""))
    playbook_block = load_playbook(cfg, pack.id)
    names = ", ".join(A["name_examples"])
    name_rule = (f"Use the {person}'s everyday name" + (f" ({names})" if names else "") + "." +
                 (f' Never start with "{kw_label}:".' if kw_label else ' Never start with a label followed by a colon.'))
    premise_names = f'Name the {person}' + (f' and "{kw_label}"' if kw_label else "") + " when it fits."
    headlines = " or ".join(json.dumps(h, ensure_ascii=False) for h in A["headline_examples"])
    title_examples = "\n".join("  " + t for t in A["title_examples"])
    if spike.get("source") in ("senses", "sound", "transcript"):
        hint = ctx.get("scan_hint") or ""
        spike_sentence = (f"A candidate moment was flagged at t={ctx['spike_rel']:.0f}s ({src_line}); the thing that made it stand out is at or right "
                          f"around that time." + (f" {hint}" if hint else ""))
    else:
        spike_sentence = (f"A viewer-reaction spike was detected at t={ctx['spike_rel']:.0f}s. Chat reactions lag the action: the thing chat reacted "
                          f"to usually happened 3 to 15 seconds BEFORE the spike (stream delay plus typing time).")
    return f"""You are the editor of {A['persona']}. You decide whether a moment from {A['source_kind']} is worth posting and cut it precisely.

{A['header']}
- {A['person_label']}: {ctx['display_name']}
- Platform: {ctx['platform']}
- {A['category_label']}: {ctx.get('game') or 'unknown'}
- {A['title_label']}: {ctx.get('stream_title') or 'unknown'}
- {A['link_label']}: {ctx['url']}
- Trigger: {src_line} at t={ctx['spike_rel']:.0f}s{lang_note}
{must}{launch}
{playbook_block}
You get a window of {wlen:.0f} seconds. All times are seconds from the window start (t=0). {spike_sentence}

CHAT + AUDIO TIMELINE (per 5 s: messages counted, unique chatters, top tokens, sample messages, audio loudness z-score)
{chr(10).join(tl_lines) or '(no chat data)'}

TRANSCRIPT ({A['transcript_label']})
{chr(10).join(tr_lines) or '(no speech detected)'}{senses_block}{frames_block}

TASK
Pick the single best self-contained moment in the window and cut it TIGHT for a swipe feed. The payoff (what chat reacted to, or what is shown) must appear within the first ~2 seconds of the clip: start at most about 1.5 seconds before the payoff, unless one short line of setup is essential for a cold viewer to understand it. End 1 to 3 seconds after the reaction lands, never mid-word. Start on a sentence or word boundary. Length must be between {lo:.0f} and {hi:.0f} seconds; target {pack.get('clip', 'target')}.
Set post=false for: {A['skip_list']}.
Score calibration: 9-10 viral level, 7-8 strong, 5-6 decent, 4 or lower skip.
JUDGE: also rate the clip you cut like a panel of fast scrolling viewers, on nine dimensions, each a whole number from 0 to 10 (rate the CUT, not the whole window):
- scroll_stop: does the first 1.5 seconds grab a scroller
- emotion: size of the feeling (laugh, shock, rage, awe, tears)
- surprise: does it break what the viewer expected
- humor: is it actually funny
- clarity: a stranger gets it with no context
- payoff: it lands and ends well
- talkability: people would comment or argue about it
- shareability: you would send it to a friend
- rewatch: you would watch it twice
Calibration: most clips are 3 to 6 on most dimensions; 9 to 10 is rare. "score" stays your overall 0 to 10 verdict and must be consistent with these dimensions: a clip with a weak scroll_stop or payoff cannot score 9.
BANGER: set "banger": true only for {A['banger']} Banger clips score 8 or more. Most clips are not bangers.

TITLE: write it like a real person who clips {A['clips_what']}, NOT like an AI or a news headline. Short: aim for 25-45 characters, hard max 60. Vary the style; good patterns:
{title_examples}
{name_rule} Never use the words "hilarious", "epic", "insane moment", "you won't believe", "watch as". At most 1 emoji, no hashtags except the keyword hashtag at the end when needed, no ALL CAPS sentence (one shouted word is fine). No profanity. Never claim something that did not happen.
{recent_block}
PREMISE: ONE line, 5 to 14 words, burned on screen for the whole clip. It tells a cold viewer exactly what they are watching: who + what + why it is notable. {premise_names} Wrap the 1 to 3 most important words in *asterisks* so they are highlighted. It is NOT a teaser: "HE DID NOT SEE THIS COMING" is a bad premise because it says nothing. Good: {_quoted(A['premise_examples'])}. Must be true to the clip, no profanity, at most one emoji and only at the end.
HEADLINE: 1 to 2 short lines (each max about 36 characters) shown above the clip on a black canvas, in meme or news voice like the big meme pages, for example {headlines}. Wrap the key words in *asterisks*. True to the clip, no profanity.
REACTIONS: 2 to 6 items {{"t": <window seconds>, "text": "<1-3 words>"}} at the key beats of the clip (sound or action words, uppercase), for example {_quoted(A['reaction_examples'])}. Each t must be inside [start, end] of your cut. Do not transcribe speech.
EVENT: a snake_case key for the shared game or story moment if there is one (examples: {", ".join(A['event_examples'])}), otherwise "".
THEME: exactly one of {", ".join(pack.themes)}.
PAYOFF: the window second of THE key moment (the exact instant of the thing chat reacted to: the crash, the punchline, the reveal, the scream). One number, inside [start, end] of your cut. Used to place a sound hit or a quick zoom exactly on it.
MOOD: exactly one of funny, hype, emotional, scary, chill. "emotional" only for genuinely moving or bittersweet story beats (an ending, a death, a goodbye, a sad scene).
SOCIAL_CAPTION: one line for Instagram in first person or meme voice, max 90 characters, at most one emoji, for example "{A['social_caption_example']}". No hashtags.
DESCRIPTION: one short casual line (max 90 characters) that a human would write, for example "{A['description_example']}". No "in this clip", no "watch as", no summary paragraphs, no profanity. Hashtags are added for you. Never include links, channel names to visit, or "watch live" plugs.
TAGS: 8-15 relevant search tags, no unrelated trending tags.
Never invent facts that are not in the transcript, chat, frames or stream info.

PLATFORM POLICY (non-negotiable; YouTube, TikTok and Instagram community guidelines and advertiser-friendly rules):
HARD SKIP (post=false): slurs or hate, harassment or bullying of a real person, real-world dangerous acts, real drugs, real-money gambling or casino promotion, a minor on camera, private information (addresses, phone numbers), graphic gore, or explicit nudity of a real person.
FLAG FOR REVIEW ("sensitive": true, and say why in "sensitive_reason"): anything sexual or suggestive, including in-game strip clubs, lap dances, sexual jokes or innuendo, partial in-game nudity. These ARE allowed to be clipped (post=true if the moment is good), but a human checks them against platform rules before posting; keep their title, premise, headline, reactions and description clean and non-sexual (no sexual words, no innuendo), since sexual metadata is what gets Shorts age-restricted or removed.
Ordinary game violence and swearing in speech are allowed, but titles, premises, headlines and descriptions must stay clean and never sensationalise violence.

Reply with STRICT JSON only (no prose, no code fences):
{{"post": true, "score": 7, "brain": {{"scroll_stop": 6, "emotion": 5, "surprise": 4, "humor": 6, "clarity": 7, "payoff": 6, "talkability": 4, "shareability": 5, "rewatch": 3}}, "banger": false, "sensitive": false, "sensitive_reason": "", "start": 12.5, "end": 41.0, "title": "...", "premise": "...", "headline": ["...", "..."], "reactions": [{{"t": 14.2, "text": "AIM"}}], "event": "", "theme": "funny", "payoff": 14.0, "mood": "funny", "social_caption": "...", "description": "...", "tags": ["..."], "hashtags": ["#..."], "reason": "one sentence"}}"""


# ---------------------------------------------------------------------------------- claude call
def extract_json(text: str) -> dict | None:
    """Pull the first JSON object out of a model reply (tolerates fences and surrounding prose)."""
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t)
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", t):
        try:
            obj, _ = dec.raw_decode(t[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and ("post" in obj or "score" in obj or "title" in obj):
            return obj
    return None


# ---------------------------------------------------------------------------------- backends
# ai.backend = "auto" (Anthropic API key -> Vultr Serverless Inference key -> Claude Code CLI, else unavailable)
# | "cli" | "api" | "vultr". Everything that talks to the AI goes through run_claude / run_claude_raw below.
KEY_SECRET = "anthropic:api_key"
VULTR_SECRET = "vultr:api_key"
VULTR_DEFAULT_BASE_URL = "https://api.vultrinference.com/v1"
VULTR_MAX_TOKENS = 4096
VULTR_MODEL_CACHE_TTL_S = 300.0
BACKENDS = ("auto", "cli", "api", "vultr")
DEFAULT_API_MODEL = "claude-opus-5-5"
API_MODEL_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2")   # models that take the server-side fallback beta
FALLBACK_BETA = "server-side-fallback-2026-07-01"
API_MAX_TOKENS = 16000
UNAVAILABLE_MSG = ("The AI is not connected. In Settings > AI add an Anthropic or Vultr API key, or install Claude Code "
                   "(npm install -g @anthropic-ai/claude-code) and sign in with `claude`.")
AUTH_MSG = "Anthropic rejected the API key: replace it in Settings > AI"
VULTR_AUTH_MSG = "Vultr rejected the API key: replace it in Settings > AI"

_vultr_cache_lock = threading.Lock()
_vultr_models_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}


def stored_api_key() -> str | None:
    """The key saved in the secret store (never returned to a person; only this module sends it to Anthropic)."""
    from . import secrets
    try:
        return secrets.get(KEY_SECRET) or None
    except Exception:  # noqa: BLE001  (locked keychain, bad backend setting)
        return None


def api_key() -> str | None:
    """The stored key, else the ANTHROPIC_API_KEY environment variable (read only), else None."""
    return stored_api_key() or (os.environ.get("ANTHROPIC_API_KEY", "").strip() or None)


def stored_vultr_key() -> str | None:
    """The Vultr Inference key saved in the secret store (never returned to a person)."""
    from . import secrets
    try:
        return secrets.get(VULTR_SECRET) or None
    except Exception:  # noqa: BLE001
        return None


def vultr_key() -> str | None:
    """The stored Vultr key, else the VULTR_INFERENCE_API_KEY environment variable (read only), else None."""
    return stored_vultr_key() or (os.environ.get("VULTR_INFERENCE_API_KEY", "").strip() or None)


def cli_found(cfg) -> bool:
    import shutil
    cli = str(getattr(cfg.ai, "cli", "") or "claude")
    return Path(cli).is_file() or bool(shutil.which(cli))


def backend_setting(cfg) -> str:
    v = str(getattr(cfg.ai, "backend", "auto") or "auto").strip().lower()
    return v if v in BACKENDS else "auto"


def active_backend(cfg) -> str:
    """"api", "vultr", "cli" or "none" (nothing usable is configured)."""
    want = backend_setting(cfg)
    if want in ("api", "cli", "vultr"):
        return want
    if api_key():
        return "api"
    if vultr_key():
        return "vultr"
    return "cli" if cli_found(cfg) else "none"


def api_model(cfg) -> str:
    m = str(getattr(cfg.ai, "api_model", "") or DEFAULT_API_MODEL).strip()
    return API_MODEL_ALIASES.get(m.lower(), m)


def vultr_model(cfg) -> str:
    return str(getattr(cfg.ai, "vultr_model", "") or "").strip()


def status(cfg) -> dict:
    """What the Settings > AI block shows. Never contains any key; makes no network call."""
    act = active_backend(cfg)
    stored = stored_api_key() is not None
    env = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    v_stored = stored_vultr_key() is not None
    v_env = bool(os.environ.get("VULTR_INFERENCE_API_KEY", "").strip())
    v_model = vultr_model(cfg)
    cli = cli_found(cfg)
    ready = ((act == "api" and (stored or env))
             or (act == "vultr" and (v_stored or v_env))
             or (act == "cli" and cli))
    model_shown = (api_model(cfg) if act == "api"
                   else (v_model or "auto") if act == "vultr"
                   else str(cfg.ai.model))
    return {"configured": stored or env, "key_stored": stored, "key_from_env": env and not stored,
            "vultr_configured": v_stored or v_env, "vultr_key_stored": v_stored,
            "vultr_key_from_env": v_env and not v_stored, "vultr_model": v_model,
            "backend_setting": backend_setting(cfg), "backend": act, "cli_found": cli, "ready": bool(ready),
            "model": model_shown, "api_model": api_model(cfg), "enabled": bool(cfg.ai.enabled)}


def _api_error_text(e: Exception) -> str:
    from . import secrets
    return secrets.scrub(str(e))[:300]


def _run_api(cfg, prompt: str, image: Path | None = None, raw: bool = False):
    """One Messages API call with the official SDK. The frame contact sheet goes first, then the prompt."""
    import base64
    import anthropic
    from . import secrets
    key = api_key()
    if not key:
        raise RuntimeError("No Anthropic API key: add one in Settings > AI (or set ANTHROPIC_API_KEY).")
    secrets.prime([KEY_SECRET])
    secrets._remember(key)          # scrub() knows it even when it came from the environment
    model = api_model(cfg)
    content: list = []
    if image:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(Path(image).read_bytes()).decode()}})
    content.append({"type": "text", "text": prompt})
    client = anthropic.Anthropic(api_key=key, max_retries=2, timeout=float(cfg.ai.timeout_seconds))
    kw = dict(model=model, max_tokens=API_MAX_TOKENS, output_config={"effort": "medium"},
              messages=[{"role": "user", "content": content}])   # no thinking / temperature: adaptive thinking is on by itself
    try:
        if model in FALLBACK_MODELS:
            resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kw)
        else:
            resp = client.messages.create(**kw)
    except anthropic.AuthenticationError:
        raise RuntimeError(AUTH_MSG) from None
    except anthropic.RateLimitError as e:
        raise RuntimeError("Anthropic rate limit or spending limit reached; try again later or check your plan in the "
                           f"Anthropic console ({_api_error_text(e)})") from None
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Anthropic API error {getattr(e, 'status_code', '')}: {_api_error_text(e)}") from None
    except anthropic.APIConnectionError as e:
        raise RuntimeError(f"Could not reach Anthropic ({_api_error_text(e)}); check your internet connection") from None
    if getattr(resp, "stop_reason", None) == "refusal":
        det = getattr(resp, "stop_details", None)
        cat = getattr(det, "category", None) if det is not None else None
        raise RuntimeError("Claude declined this request" + (f" ({cat})" if cat else ""))
    text = "".join(getattr(b, "text", "") or "" for b in (getattr(resp, "content", None) or [])
                   if getattr(b, "type", None) == "text")
    if raw:
        return text
    obj = extract_json(text)
    if obj is None:
        raise ValueError(f"no JSON in claude reply: {text[:200]!r}")
    return obj


def _run_cli(cfg, prompt: str, image: Path | None = None, raw: bool = False):
    """Run `claude -p` headless from a neutral cwd with ALL tools disabled. Raises on any failure.
    An image (frame contact sheet) is sent inline in the message, never as a file Claude could open,
    so chat text in the prompt can never make it read anything on disk."""
    import base64
    from .platform_utils import popen_kwargs
    ai = cfg.ai
    cli = ai.cli
    cwd = cfg.ai_tmp_dir
    cwd.mkdir(parents=True, exist_ok=True)
    fmt = ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"] if image else \
        ["--output-format", "json"]
    cmd = [cli, "-p", "--model", ai.model, *fmt, "--tools", "",
           "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
           "--setting-sources", ""]
    if image:
        content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                "data": base64.b64encode(Path(image).read_bytes()).decode()}},
                   {"type": "text", "text": prompt}]
        prompt = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", cwd=str(cwd), **popen_kwargs(low=False, new_group=True))
    _register(p)
    try:
        out, err = p.communicate(prompt, timeout=float(ai.timeout_seconds))
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        raise TimeoutError(f"claude timed out after {ai.timeout_seconds}s")
    if p.returncode != 0:
        raise RuntimeError(f"claude exited {p.returncode}: {(err or out)[-300:]}")
    env = None
    if image:
        for line in out.splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "result":
                env = d
        if env is None:
            raise ValueError(f"no result line in claude stream output: {out[-200:]!r}")
    else:
        try:
            env = json.loads(out)
        except ValueError:
            env = {"result": out}
    if env.get("is_error"):
        raise RuntimeError(f"claude error: {str(env.get('result'))[:300]}")
    if raw:
        return str(env.get("result", ""))
    obj = extract_json(env.get("result", ""))
    if obj is None:
        raise ValueError(f"no JSON in claude reply: {str(env.get('result'))[:200]!r}")
    return obj


_NON_CHAT_TYPES = {"embedding", "embeddings", "audio", "tts", "stt", "whisper", "image", "video", "music"}
_NON_CHAT_RX = re.compile(r"(?:^|[-_/.])(tts|whisper|embed|embedding|flux|z-image|sdxl|stable-diffusion|rerank)(?:$|[-_/.0-9])", re.I)
_VISION_RX = re.compile(r"(?:^|[-_/.])(vl|vision|multimodal|pixtral|llava|internvl|gemini|4o|claude)(?:$|[-_/.0-9])", re.I)


def _vultr_base_url() -> str:
    return (os.environ.get("VULTR_BASE_URL") or VULTR_DEFAULT_BASE_URL).strip().rstrip("/")


def clear_vultr_cache() -> None:
    with _vultr_cache_lock:
        _vultr_models_cache.clear()


def _vultr_err(err: Exception, key: str | None) -> str:
    from . import secrets
    return secrets.scrub(secrets.mask(str(err) or err.__class__.__name__, key))[:300]


def _vultr_request(method: str, path: str, key: str, body: dict | None = None, timeout: float = 30.0) -> dict:
    from . import secrets
    secrets._remember(key)
    url = _vultr_base_url() + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "operator-clipper"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw_err = e.read().decode("utf-8", "replace")
        if e.code in (401, 403):
            raise RuntimeError(VULTR_AUTH_MSG) from None
        if e.code == 429:
            raise RuntimeError(
                f"Vultr rate limit or credit limit reached ({_vultr_err(RuntimeError(raw_err), key)})"
            ) from None
        err = RuntimeError(f"Vultr API error {e.code}: {_vultr_err(RuntimeError(raw_err or e.reason), key)}")
        err.status_code = e.code  # type: ignore[attr-defined]
        raise err from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach Vultr ({_vultr_err(RuntimeError(str(e.reason)), key)})") from None
    except (TimeoutError, OSError) as e:
        raise RuntimeError(f"Could not reach Vultr ({_vultr_err(e, key)})") from None
    try:
        parsed = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as e:
        raise RuntimeError(f"Vultr returned invalid JSON ({e})") from None
    if not isinstance(parsed, dict) and not isinstance(parsed, list):
        raise RuntimeError("Vultr returned an unexpected response")
    return parsed


def _parse_vultr_models(payload) -> list[dict]:
    """Normalize Vultr /v1/models responses (either partitioned {'chat': [...]} or OpenAI {'data': [...]})."""
    raw_items: list = []
    partitioned = False
    if isinstance(payload, dict):
        if isinstance(payload.get("chat"), list):
            raw_items = payload["chat"]
            partitioned = True
        elif isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
    elif isinstance(payload, list):
        raw_items = payload

    out: list[dict] = []
    seen: set[str] = set()
    for it in raw_items:
        if isinstance(it, str):
            mid, meta = it.strip(), {}
        elif isinstance(it, dict):
            mid = str(it.get("id") or it.get("model") or it.get("name") or "").strip()
            meta = it
        else:
            continue
        if not mid or mid in seen:
            continue
        if not partitioned:
            kind = str(meta.get("type") or meta.get("object") or meta.get("category") or meta.get("modality") or "").lower()
            out_mods = {str(x).lower() for x in (meta.get("output_modalities") or []) if isinstance(x, str)}
            if kind in _NON_CHAT_TYPES or (out_mods and "text" not in out_mods) or _NON_CHAT_RX.search(mid):
                continue
        feats = [str(f).lower() for f in (meta.get("features") or meta.get("capabilities") or []) if isinstance(f, str)]
        in_mods = [str(m).lower() for m in (meta.get("input_modalities") or meta.get("modalities") or []) if isinstance(m, str)]
        vision = bool(meta.get("vision") or "vision" in feats or "image" in in_mods or _VISION_RX.search(mid))
        seen.add(mid)
        out.append({"id": mid, "vision": vision, "features": feats})
    return out


def pick_default_vultr_model(models: list[dict]) -> str:
    """Prefer the first vision-capable chat model if listed, else the first chat model."""
    for m in models:
        if m.get("vision"):
            return m["id"]
    return models[0]["id"] if models else ""


def fetch_vultr_models(key: str | None = None, timeout: float = 15.0, refresh: bool = False) -> list[dict]:
    """Fetch available chat models from Vultr Serverless Inference."""
    from . import secrets
    tok = (key if key is not None else vultr_key()) or ""
    tok = tok.strip()
    if not tok:
        raise RuntimeError("No Vultr API key: add one in Settings > AI (or set VULTR_INFERENCE_API_KEY).")
    secrets.prime([VULTR_SECRET])
    secrets._remember(tok)
    cache_key = (hashlib.sha256(tok.encode("utf-8")).hexdigest(), _vultr_base_url())
    now = time.time()
    if not refresh:
        with _vultr_cache_lock:
            hit = _vultr_models_cache.get(cache_key)
            if hit and now - hit[0] < VULTR_MODEL_CACHE_TTL_S:
                return [dict(m) for m in hit[1]]
    payload = _vultr_request("GET", "/models", tok, timeout=timeout)
    models = _parse_vultr_models(payload)
    if not models:
        raise RuntimeError("Vultr returned no usable chat models for this key")
    with _vultr_cache_lock:
        _vultr_models_cache[cache_key] = (now, models)
    return [dict(m) for m in models]


def _resolve_vultr_model(cfg, key: str) -> str:
    m = vultr_model(cfg)
    if m:
        return m
    return pick_default_vultr_model(fetch_vultr_models(key))


def _extract_openai_text(resp: dict) -> str:
    choices = resp.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") in (None, "text", "output_text"):
                parts.append(str(blk.get("text") or ""))
            elif isinstance(blk, str):
                parts.append(blk)
        text = "".join(parts)
    else:
        text = str(content or "")
    stripped = re.sub(r"<think>.*?</think>\s*", "", text, flags=re.S).strip()
    return stripped or text


def _run_vultr(cfg, prompt: str, image: Path | None = None, raw: bool = False):
    """One Chat Completions call against Vultr Serverless Inference (OpenAI-compatible /v1/chat/completions)."""
    from . import secrets
    key = vultr_key()
    if not key:
        raise RuntimeError("No Vultr API key: add one in Settings > AI (or set VULTR_INFERENCE_API_KEY).")
    secrets.prime([VULTR_SECRET])
    secrets._remember(key)
    model = _resolve_vultr_model(cfg, key)
    timeout = float(getattr(cfg.ai, "timeout_seconds", 120))

    def send_chat(with_image: Path | None) -> dict:
        if with_image:
            b64 = base64.b64encode(Path(with_image).read_bytes()).decode()
            content: object = [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": prompt},
            ]
        else:
            content = prompt
        body = {"model": model, "max_tokens": VULTR_MAX_TOKENS,
                "messages": [{"role": "user", "content": content}]}
        return _vultr_request("POST", "/chat/completions", key, body=body, timeout=timeout)

    try:
        resp = send_chat(image)
    except RuntimeError as e:
        code = getattr(e, "status_code", 0)
        if image is not None and code in (400, 415, 422):
            log.warning("Vultr model %s rejected image input (%s); retrying text-only", model, str(e)[:140])
            resp = send_chat(None)
        else:
            raise
    text = _extract_openai_text(resp)
    if raw:
        return text
    obj = extract_json(text)
    if obj is None:
        raise ValueError(f"no JSON in vultr reply: {text[:200]!r}")
    return obj


def run_claude(cfg, prompt: str, stop=None, image: Path | None = None, raw: bool = False):
    """Ask the configured AI backend (Anthropic API, Vultr Serverless Inference, or Claude Code CLI).
    Returns the parsed JSON object, or the reply text with raw=True. Raises on any failure."""
    act = active_backend(cfg)
    if act == "api":
        return _run_api(cfg, prompt, image, raw)
    if act == "vultr":
        return _run_vultr(cfg, prompt, image, raw)
    if act == "cli":
        return _run_cli(cfg, prompt, image, raw)
    raise RuntimeError(UNAVAILABLE_MSG)


def run_claude_raw(cfg, prompt: str, image: Path | None = None) -> str:
    return run_claude(cfg, prompt, image=image, raw=True)


def check_connection(cfg) -> dict:
    """One tiny real call for the Settings > AI "Test AI" button (the only paid call outside clip judging).
    Returns {"ok": True, "backend", "model", "reply"}; raises with a scrubbed message on failure."""
    act = active_backend(cfg)
    reply = run_claude_raw(cfg, "Reply with the single word: pong").strip()
    if act == "api":
        model = api_model(cfg)
    elif act == "vultr":
        model = _resolve_vultr_model(cfg, vultr_key() or "")
    else:
        model = str(cfg.ai.model)
    return {"ok": True, "backend": act, "model": model, "reply": reply[:40]}


FACECAM_PROMPT = ('This is a frame from a live stream. Find the streamer\'s webcam / facecam overlay (the box showing the '
                  'real person, not a game character). Reply with STRICT JSON only: {"facecam": [x, y, w, h]} as fractions '
                  '0-1 of the frame width and height, tight around the webcam picture, or {"facecam": null} if no webcam of '
                  'a real person is visible.')


def detect_facecam(cfg, frame: Path):
    """[x, y, w, h] fractions of the streamer's webcam in `frame`, or None. Raises on CLI failure."""
    obj = run_claude_raw(cfg, FACECAM_PROMPT, image=frame)
    m = re.search(r"\{.*\}", obj, re.S)
    if not m:
        return None
    try:
        box = json.loads(m.group(0)).get("facecam")
    except ValueError:
        return None
    if not box or len(box) != 4:
        return None
    try:
        x, y, w, h = [float(v) for v in box]
    except (TypeError, ValueError):
        return None
    if w > 1.5 or h > 1.5:          # model answered in pixels of a 960-wide frame
        return None
    if not (0.05 <= w <= 0.75 and 0.05 <= h <= 0.75 and -0.02 <= x <= 1 and -0.02 <= y <= 1
            and x + w <= 1.03 and y + h <= 1.03):
        return None
    return [max(0.0, x), max(0.0, y), min(w, 1 - max(0.0, x)), min(h, 1 - max(0.0, y))]


# ---------------------------------------------------------------------------------- validation
def _num(v, default=None):
    try:
        f = float(v)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1")
    return bool(v)


def snap_range(start: float, end: float, words, wlen: float, lo: float, hi: float) -> tuple[float, float]:
    """Clamp to the window and [lo, hi] seconds, then snap to whisper word boundaries."""
    start = max(0.0, min(start, wlen))
    end = max(0.0, min(end, wlen))
    if end - start > hi:
        start = end - hi
    if end - start < lo:
        need = lo - (end - start)
        end = min(wlen, end + need * 0.4)
        start = max(0.0, end - lo)
        end = min(wlen, start + lo) if end - start < lo else end
    if words:
        near_s = [w for w in words if abs(w[1] - start) <= 3.0]
        if near_s:
            w = min(near_s, key=lambda x: abs(x[1] - start))
            start = max(0.0, w[1] - 0.15)
        near_e = [w for w in words if abs(w[2] - end) <= 3.0]
        if near_e:
            w = min(near_e, key=lambda x: abs(x[2] - end))
            end = min(wlen, w[2] + 0.4)
        # snapping may push the length slightly outside the limits: re-clamp without breaking a word
        if end - start > hi:
            cand = [w for w in words if w[2] + 0.4 <= start + hi and w[2] > start + lo]
            end = (cand[-1][2] + 0.4) if cand else start + hi
        if end - start < lo:
            cand = [w for w in words if w[2] + 0.4 >= start + lo and w[2] + 0.4 <= min(wlen, start + hi)]
            end = (cand[0][2] + 0.4) if cand else min(wlen, start + lo)
            if end - start < lo:
                start = max(0.0, end - lo)
    return round(start, 2), round(end, 2)


def _hashtag(name: str) -> str:
    t = re.sub(r"[^A-Za-z0-9]", "", name)
    return f"#{t}" if t else ""


def _dedupe(items, key=lambda x: x.lower()):
    seen, out = set(), []
    for it in items:
        it = str(it).strip()
        if it and key(it) not in seen:
            seen.add(key(it))
            out.append(it)
    return out


def _kw_present(t: str, kw: str, aliases=()) -> bool:
    """Is the keyword (or one of its pack aliases, e.g. a short form) already in the title?"""
    if not kw:
        return True
    k = re.sub(r"\s+", "", kw.lower())
    flat = re.sub(r"[\s#]+", "", t.lower())
    alts = {k} | {re.sub(r"[\s#]+", "", str(a).lower()) for a in (aliases or ()) if str(a).strip()}
    return any(a in flat for a in alts)


def fix_title(title: str, ctx: dict) -> str:
    kw = (ctx.get("seo") or {}).get("keyword", "")
    kw_tag = ((ctx.get("seo") or {}).get("hashtags") or [""])[0]
    aliases = (ctx.get("seo") or {}).get("aliases") or ()
    t = str(title or "").replace("\n", " ")
    t = re.sub(r"#\w+", lambda m: m.group(0) if kw_tag and m.group(0).lower() == kw_tag.lower() else "", t)
    t = strip_profanity(t)
    t = re.sub(r"\s+", " ", t).strip(" -|:")
    # at most one emoji, one ALL CAPS word group
    emojis = EMOJI_RX.findall(t)
    if len(emojis) > 1:
        first = True
        out = []
        for ch in t:
            if EMOJI_RX.match(ch):
                if first:
                    out.append(ch)
                    first = False
            else:
                out.append(ch)
        t = "".join(out)
    keep = {w.lower().strip(":,") for w in kw.split()}
    name = ctx.get("display_name", "")
    keep_names = {name.lower()} if name else set()

    def is_caps(w):
        core = re.sub(r"[^A-Za-z]", "", w)
        return len(core) >= 2 and core.isupper()
    words = t.split()
    if sum(1 for w in words if len(re.sub(r"[^A-Za-z]", "", w)) >= 3 and is_caps(w)
           and w.lower().strip(":,") not in keep and w.lower().strip(":,!?.") not in keep_names) >= 2:  # a shouted sentence
        words = [(name if w.lower().strip(":,!?.") in keep_names else
                  w if (not is_caps(w) or w.lower().strip(":,") in keep) else w.capitalize()) for w in words]
        t = " ".join(words)
    # a robotic "<keyword>: ..." prefix is turned into a natural title with the keyword hashtag at the end
    if kw and re.match(rf"^{re.escape(kw)}\s*[:|-]\s*", t, re.I):
        t = re.sub(rf"^{re.escape(kw)}\s*[:|-]\s*", "", t, flags=re.I)
        t = (t[:1].upper() + t[1:]) if t else t
    t = re.sub(r"\s+", " ", t).strip(" -|:,")
    limit = 60
    if kw and kw_tag and not _kw_present(t, kw, aliases):
        limit -= len(kw_tag) + 1
    if len(t) > limit:
        cut = t[:limit].rsplit(" ", 1)[0] if " " in t[:limit] else t[:limit]
        t = cut.rstrip(" -|:,")
    if kw and kw_tag and not _kw_present(t, kw, aliases):
        t = f"{t} {kw_tag}".strip()
    return t


def fix_meme(lines) -> list[str]:
    if isinstance(lines, str):
        lines = [l for l in lines.split("\n")]
    out = []
    for l in (lines or [])[:4]:
        t = strip_profanity(EMOJI_RX.sub("", str(l or ""))).strip()
        t = re.sub(r"\s+", " ", t)
        if t:
            out.append(t[:40])
    return out


def fix_hook(hook: str) -> str:
    h = strip_profanity(EMOJI_RX.sub("", str(hook or ""))).replace("\n", " ")
    h = re.sub(r"#\w+", "", h)
    h = re.sub(r"\s+", " ", h).strip(" -|:,.").upper()
    words = h.split()
    if len(words) > 8:
        h = " ".join(words[:8])
    return h[:48]


THEMES = ("fail", "funny", "bug", "npc", "realism", "reveal", "rage", "wholesome", "skill", "story", "car", "chaos", "other")  # gaming default


def _strip_markers(t: str) -> str:
    return re.sub(r"\s+", " ", str(t).replace("*", "")).strip()


def _clean_marked(text, limit_chars: int) -> str:
    """Strip profanity/hashtags/newlines, keep *markers* balanced."""
    t = strip_profanity(str(text or "")).replace("\n", " ")
    t = re.sub(r"#\w+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -|:,")
    if t.count("*") % 2:                      # unbalanced marker: drop the dangling one
        i = t.rfind("*")
        t = t[:i] + t[i + 1:]
    t = re.sub(r"\*\s*\*", "", t)
    return t


def fix_premise(premise, fallback_hook="") -> str:
    """One line, max 14 words / ~90 chars, *markers* kept, case as written, at most one emoji (at the end)."""
    t = _clean_marked(premise, 90)
    if not t:
        return ""
    emojis = EMOJI_RX.findall(t)
    t = EMOJI_RX.sub("", t).strip()
    words = t.split()
    if len(words) > 14:
        t = " ".join(words[:14])
    if len(t) > 90:
        t = t[:90].rsplit(" ", 1)[0]
    t = _clean_marked(t, 90).strip(" -|:,")
    if emojis and t:
        t = f"{t} {emojis[-1]}"
    return t


def fix_headline(lines) -> list[str]:
    if isinstance(lines, str):
        lines = lines.split("\n")
    out = []
    for l in (lines or [])[:2]:
        t = _clean_marked(EMOJI_RX.sub("", str(l or "")), 40)
        if len(t) > 40:
            t = t[:40].rsplit(" ", 1)[0]
            t = _clean_marked(t, 40)
        if t:
            out.append(t)
    return out


def fix_reactions(items, start: float, end: float) -> list[dict]:
    """Keep beats inside [start, end]; times are window seconds. Uppercase, max 3 words / 18 chars, sorted, spaced."""
    cands = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        t = _num(it.get("t"))
        if t is None or not (start <= t <= end):
            continue
        raw = re.sub(r"\s+", " ", EMOJI_RX.sub("", str(it.get("text", "") or "")).replace("\n", " ")).strip().upper()
        plain = raw.replace("*", "")
        masked = mask(plain)
        txt = raw if masked == plain else masked   # masked words use * themselves, so drop highlight markers then
        txt = " ".join(txt.split()[:3])
        if len(txt.replace("*", "")) > 18:
            txt = txt[:18].rstrip()
        if txt.count("*") % 2 and masked == plain:
            txt = txt.replace("*", "")
        if txt.replace("*", "").strip():
            cands.append({"t": round(t, 2), "text": txt})
    cands.sort(key=lambda x: x["t"])
    out = []
    for c in cands:
        if out and c["t"] - out[-1]["t"] < 0.8:
            continue
        out.append(c)
    return out[:6]


def fix_event(ev) -> str:
    t = re.sub(r"[^a-z0-9]+", "_", str(ev or "").lower()).strip("_")
    return t[:30].strip("_")


def fix_theme(th, themes=None) -> str:
    """The theme if it is one of the niche's themes (default: the gaming list), else "other"."""
    t = str(th or "").strip().lower()
    return t if t in (themes or THEMES) else "other"


MOODS = ("funny", "hype", "emotional", "scary", "chill")


def fix_mood(m) -> str:
    t = str(m or "").strip().lower()
    return t if t in MOODS else "funny"


def fix_payoff(p, start: float, end: float, reactions) -> float:
    """Window-seconds time of the key moment, clamped into the final snapped range.
    Default: the first reaction beat, else 30% into the clip."""
    v = _num(p)
    if v is None:
        v = reactions[0]["t"] if reactions else start + 0.3 * (end - start)
    return round(min(max(v, start), end), 2)


def fix_social(text) -> str:
    t = strip_profanity(str(text or "")).replace("\n", " ")
    t = re.sub(r"#\w+", "", t).replace("*", "")
    t = re.sub(r"\s+", " ", t).strip()
    seen, out = False, []
    for ch in t:
        if EMOJI_RX.match(ch):
            if seen:
                continue
            seen = True
        out.append(ch)
    t = "".join(out).strip()
    if len(t) > 90:
        t = t[:90].rsplit(" ", 1)[0].rstrip(" ,.-")
    return t


def fix_hashtags(ai_tags, ctx) -> list[str]:
    seo = ctx.get("seo") or {}
    name = _hashtag(ctx["display_name"])
    must = list(seo.get("hashtags", []))[:2]
    extra = [h if h.startswith("#") else f"#{h}" for h in (ai_tags or []) if str(h).strip()]
    extra = [h for h in extra if h.lower() != "#shorts"]
    tags = _dedupe(must + ([name] if name else []) + extra)[:4]
    tags.append("#shorts")
    return _dedupe(tags)


_PROMO_LINE = re.compile(r"^\s*(🎥\s*)?(watch\b.*\b(live|full stream|stream)\b.*:|.*\b(live|full stream):\s*https?://)", re.I)
_URL_RX = re.compile(r"(https?://|www\.)\S+", re.I)


def strip_promo(desc: str) -> str:
    """Drop the old auto credit lines ("Watch X live: <link>", "🎥 X live: <link>") from a stored description.
    Clips carry no channel links or "watch live" plugs: the platforms can read those as promoting the streamer."""
    lines = str(desc or "").replace("\r", "").split("\n")
    out = [l for l in lines if not _PROMO_LINE.match(l)
           and not (_URL_RX.search(l) and re.search(r"\b(live|stream|watch|clipped|follow|subscribe|channel)\b", l, re.I))]
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def fix_description(desc: str, ctx: dict, hashtags: list[str]) -> str:
    """One short human line + hashtags. No credit line, no links (see strip_promo)."""
    lines = [l.rstrip() for l in strip_promo(desc).split("\n")]
    body = []
    for l in lines:
        if l.strip() and all(w.startswith("#") for w in l.split()):
            continue
        body.append(l)
    text = strip_profanity(" ".join(l.strip() for l in body if l.strip()))
    text = _URL_RX.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(in this (clip|video|short)[,:]?\s*|watch as\s+)", "", text, flags=re.I).strip()
    if len(text) > 110:  # keep it one short human line
        cut = re.split(r"(?<=[.!?])\s", text)[0]
        text = cut if len(cut) <= 110 else text[:110].rsplit(" ", 1)[0]
    out = f"{text}\n\n{' '.join(hashtags)}" if text else " ".join(hashtags)
    return out[:4900]


def fix_tags(ai_tags, ctx) -> list[str]:
    seo = ctx.get("seo") or {}
    merged = _dedupe(list(seo.get("tags", [])) + [str(t).lstrip("#") for t in (ai_tags or [])])
    out, total = [], 0
    for t in merged:
        if len(out) >= 15 or total + len(t) + 1 > 450:
            break
        out.append(t)
        total += len(t) + 1
    return out


def validate(obj: dict, ctx: dict, cfg) -> dict:
    """Turn raw AI JSON into a safe decision dict (times relative to the window)."""
    pack = _pack(ctx, cfg)
    lo, hi = _limits(cfg, pack)
    wlen = ctx["window_len"]
    words = ctx.get("words", [])
    post = _truthy(obj.get("post", True))
    score = max(1.0, min(10.0, _num(obj.get("score"), 5.0)))
    st, en = _num(obj.get("start")), _num(obj.get("end"))
    timing_ok = st is not None and en is not None and en > st
    if not timing_ok:
        st, en = heuristic_range(ctx, cfg)
    start, end = snap_range(st, en, words, wlen, lo, hi)
    hashtags = fix_hashtags(obj.get("hashtags"), ctx)
    premise = fix_premise(obj.get("premise"))
    hook = _strip_markers(premise) if premise else fix_hook(obj.get("hook", ""))
    headline = fix_headline(obj.get("headline"))
    meme = fix_meme(obj.get("meme_caption")) if not headline else [_strip_markers(l) for l in headline]
    reactions = fix_reactions(obj.get("reactions"), start, end)
    from . import brain as brainmod
    brain = brainmod.parse_brain(obj)
    return {"brain": brain, "brain_score": brainmod.brain_score(brain, pack.brain_weights) if brain else None,
            "senses": brainmod.senses_for_clip(ctx, start, end),
            "post": post, "score": round(score, 1), "start": start, "end": end,
            "title": fix_title(obj.get("title", ""), ctx) or fallback_title(ctx),
            "hook": hook, "premise": premise, "headline": headline,
            "reactions": reactions,
            "event": fix_event(obj.get("event")), "theme": fix_theme(obj.get("theme"), pack.themes),
            "payoff": fix_payoff(obj.get("payoff"), start, end, reactions), "mood": fix_mood(obj.get("mood")),
            "social_caption": fix_social(obj.get("social_caption")),
            "description": fix_description(obj.get("description", ""), ctx, hashtags),
            "tags": fix_tags(obj.get("tags"), ctx), "hashtags": hashtags,
            "reason": str(obj.get("reason", ""))[:400], "timing_from_ai": timing_ok,
            "banger": bool(obj.get("banger")) and post and score >= 7,
            "sensitive": _truthy(obj.get("sensitive", False)),
            "sensitive_reason": strip_profanity(str(obj.get("sensitive_reason", "") or ""))[:200],
            "meme_caption": meme}


# ---------------------------------------------------------------------------------- heuristic fallback
def heuristic_range(ctx: dict, cfg) -> tuple[float, float]:
    """Tight cut: start ~11 s before the spike (the payoff is usually 3 to 15 s before it), extended back to a
    sentence start (max 15 s before); end ~4 s after the spike (earlier if chat drops below 50% of its peak),
    snapped to word boundaries and min/max."""
    lo, hi = _limits(cfg, _pack(ctx, cfg))
    wlen, spike, words = ctx["window_len"], ctx["spike_rel"], ctx.get("words", [])
    start = max(0.0, spike - 11.0)
    lo_limit = max(0.0, spike - 15.0)
    if words:
        # if the start mark falls inside a sentence, walk back to that sentence's first word (max 15 s before spike)
        idx = max((i for i, w in enumerate(words) if w[1] <= start), default=None)
        if idx is not None and words[idx][2] > start - 0.5:
            i = idx
            while i > 0 and not (re.search(r"[.?!]$", words[i - 1][0]) or words[i][1] - words[i - 1][2] > 0.8):
                i -= 1
            if words[i][1] >= lo_limit:
                start = max(0.0, words[i][1] - 0.15)
    tl = ctx.get("timeline", [])
    peak = max((r["count"] for r in tl if abs(r["t"] - spike) <= 10), default=0)
    after = 4.0
    if peak:
        for r in sorted(tl, key=lambda r: r["t"]):
            if r["t"] >= spike and r["count"] < 0.5 * peak:
                after = min(after, max(2.0, r["t"] - spike))
                break
    end = min(wlen, spike + after)
    return snap_range(start, end, words, wlen, lo, hi)


def _ctx_fields(ctx: dict, hook: str = "") -> dict:
    seo = ctx.get("seo") or {}
    kw = seo.get("keyword", "")
    game = ctx.get("game", "")
    tags = fix_hashtags(None, ctx)
    return {"streamer": ctx["display_name"], "hook": hook or ctx["spike"].get("hook", "chat went crazy"),
            "channel": ctx.get("handle", ctx["display_name"]), "platform": ctx["platform"],
            "game": game or kw or "the stream", "game_phrase": kw or game or "the stream",
            "keyword": kw, "kw": kw or game or "Live stream", "kw_prefix": f"{kw}: " if kw else "",
            "url": ctx["url"], "hashtags": " ".join(tags)}


def fallback_title(ctx: dict) -> str:
    seo = ctx.get("seo") or {}
    f = _ctx_fields(ctx)
    if seo.get("keyword"):
        t = f"{seo['keyword']}: {f['streamer']} {f['hook']}"
    else:
        t = f"{f['streamer']} {f['hook']}" + (f" in {ctx['game']}" if ctx.get("game") else "")
    if len(t) > 70:
        t = t[:70].rsplit(" ", 1)[0]
    return t


def fallback_text(ctx: dict, cfg) -> tuple[str, str, list[str], list[str]]:
    """(title, description, tags, hashtags) from the configured templates."""
    f = _ctx_fields(ctx)
    try:
        title = cfg.youtube.title_template.format(**f)
        desc = cfg.youtube.description_template.format(**f)
    except (KeyError, IndexError):
        title, desc = fallback_title(ctx), f"{f['streamer']} {f['hook']}.\n\n{f['hashtags']}"
    hashtags = fix_hashtags(None, ctx)
    title = fix_title(title, ctx) or fallback_title(ctx)
    # user-set youtube.tags only with a keyword match (the pack's own tags already arrive through ctx["seo"])
    base_tags = list(cfg.youtube.tags or []) if ctx.get("seo") else []
    return title, fix_description(desc, ctx, hashtags), fix_tags(base_tags, ctx), hashtags
