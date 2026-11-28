"""Policy text cleaning: mask profanity and slurs in captions, titles, hooks and descriptions.

Strong profanity in titles, thumbnails or early captions limits ads on YouTube (advertiser-friendly guidelines),
and slurs break every platform's hate-speech rules, so burned-in text and metadata are always masked.
"""
from __future__ import annotations

import re

# slurs: always fully masked
_SLURS = [r"n+[i1]+gg+(?:a|er|as|ers|uh|az)?s?", r"f+[a@]+gg?(?:ot|ots|y)?", r"retard(?:ed|s)?", r"tr[a@]nn(?:y|ies)",
          r"ch[i1]nk", r"sp[i1]c", r"k[i1]ke", r"coon"]
# strong profanity: first letter kept, rest masked (f***)
_PROFANE = [r"(?:mother)?f+u+c*k+(?:ing|in|er|ers|ed|s)?", r"sh[i1]t+(?:ty|s|ting)?", r"b[i1]tch(?:es|y)?", r"cunt+s?",
            r"d[i1]ck(?:head|s)?", r"puss(?:y|ies)", r"c[o0]ck(?:s)?", r"assh[o0]le?s?", r"bastards?", r"wh[o0]res?",
            r"sluts?", r"wank(?:er|ers)?", r"cum", r"porn"]
_SLUR_RX = re.compile(r"\b(?:" + "|".join(_SLURS) + r")\b", re.I)
_PROF_RX = re.compile(r"\b(?:" + "|".join(_PROFANE) + r")\b", re.I)


def _stars(m: re.Match, keep_first: bool) -> str:
    w = m.group(0)
    return (w[0] + "*" * (len(w) - 1)) if keep_first else "*" * len(w)


def mask(text: str) -> str:
    if not text:
        return text
    text = _SLUR_RX.sub(lambda m: _stars(m, False), text)
    return _PROF_RX.sub(lambda m: _stars(m, True), text)


def has_profanity(text: str) -> bool:
    return bool(text) and bool(_SLUR_RX.search(text) or _PROF_RX.search(text))


def strip_profanity(text: str) -> str:
    """For titles / hooks / descriptions: drop the word entirely rather than leave a bleeped word."""
    if not text:
        return text
    t = _SLUR_RX.sub("", text)
    t = _PROF_RX.sub("", t)
    t = re.sub(r"\b\w\*{2,}\w*\b|\*{3,}", "", t)  # already-bleeped words (f***ing)
    return re.sub(r"\s{2,}", " ", t).strip(" ,.-")
