"""How alike names are: a file's, and a game's or a dump's as the DATs name it."""

from __future__ import annotations

import re

_WORD = re.compile(r"[a-z0-9]+")
# Older names give revisions letters, as No-Intro once did: Rev A is today's Rev 1, Rev B Rev 2.
_REVISION = re.compile(r"\brev[\s_-]*([a-z])\b")


def key(name: str) -> str:
    """A name as it's compared: in lower case, with a revision's letter as its number."""
    return _REVISION.sub(lambda m: f"rev {ord(m.group(1)) - ord('a') + 1}", name.lower())


def words(name: str) -> set[str]:
    return set(_WORD.findall(key(name)))


def similarity(a: str, b: str) -> float:
    """How alike two names are, from 0 to 1, by their words: tags in brackets count, case and punctuation don't."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)
