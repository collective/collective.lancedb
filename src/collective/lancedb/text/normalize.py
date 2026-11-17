"""Normalization for matching.

The values in the full-text columns, the leaves of a query and the
positions of the highlighted snippets all go through this module, so that
what is indexed and what is searched are compared in the same form.

The rule is NFKC, then ``casefold()``, then NFKC again, then whitespace
folding (runs of whitespace become one space, leading and trailing
whitespace is dropped). ``casefold()`` rather than ``lower()`` folds the
sharp s (U+00DF); its output is not always normalized, hence the second
NFKC. The rule is idempotent: normalizing a normalized string does not change it.
"""

from __future__ import annotations

import functools
import sys
import unicodedata
from dataclasses import dataclass

# Raise when the rule changes: values indexed with another rule no longer
# match the leaves of a query.
NORMALIZE_VERSION = "normalize-1"

_JAMO_V_T = range(0x1160, 0x1200)


@dataclass(frozen=True)
class NormalizedText:
    """The normalized text and, for each of its characters, the position in
    the input it came from.

    ``origins`` has the length of ``text``, never decreases and stays in the
    range of the input. A character that expands to several characters gives
    them all the position of its chunk; folded whitespace points to the first
    whitespace character of the run.
    """

    text: str
    origins: tuple[int, ...]


def unicode_version() -> str:
    """The Unicode version of the running Python; indexed values depend on it."""
    return unicodedata.unidata_version


def normalize_for_match(text: str | None) -> str:
    return normalize_with_origins(text).text


def normalize_with_origins(text: str | None) -> NormalizedText:
    """Normalize ``text`` and keep, for each output character, its origin.

    The input is normalized chunk by chunk, a chunk being a character and the
    characters after it that may combine with what precedes them.
    Composition never crosses a chunk boundary, so the result equals the rule
    applied to the whole string.
    """
    if not text:
        return NormalizedText("", ())
    chars: list[str] = []
    origins: list[int] = []
    for start, chunk in _chunks(text):
        for char in _rule(chunk):
            chars.append(char)
            origins.append(start)
    return _fold_whitespace(chars, origins)


def _rule(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return unicodedata.normalize("NFKC", folded)


def _chunks(text: str) -> list[tuple[int, str]]:
    chunks: list[tuple[int, str]] = []
    for index, char in enumerate(text):
        if chunks and _joins_previous(char):
            start, chunk = chunks[-1]
            chunks[-1] = (start, chunk + char)
        else:
            chunks.append((index, char))
    return chunks


@functools.cache
def _joins_previous(char: str) -> bool:
    """Whether ``char`` may combine with the character before it.

    Both the NFKC form and the full rule are looked at: a character whose
    form changes on case folding is kept with its neighbour, which only makes
    a chunk larger.
    """
    return any(
        _starts_joining(form)
        for form in (unicodedata.normalize("NFKC", char), _rule(char))
    )


def _starts_joining(form: str) -> bool:
    first = form[0]
    return (
        unicodedata.combining(first) != 0
        or ord(first) in _JAMO_V_T
        or first in _second_of_composition()
    )


@functools.cache
def _second_of_composition() -> frozenset[str]:
    """Characters of combining class 0 that are the second part of a
    canonical composition.

    Counted from the running ``unicodedata`` because the set depends on the
    Unicode version.
    """
    found = set()
    for code in range(sys.maxunicode + 1):
        decomposition = unicodedata.decomposition(chr(code))
        if not decomposition or decomposition.startswith("<"):
            continue
        parts = decomposition.split()
        if len(parts) != 2:
            continue
        first, second = (chr(int(part, 16)) for part in parts)
        if unicodedata.combining(second) == 0 and unicodedata.normalize(
            "NFC", first + second
        ) == chr(code):
            found.add(second)
    return frozenset(found)


def _fold_whitespace(chars: list[str], origins: list[int]) -> NormalizedText:
    out: list[str] = []
    out_origins: list[int] = []
    pending: int | None = None
    for char, origin in zip(chars, origins, strict=True):
        if char.isspace():
            if out and pending is None:
                pending = origin
            continue
        if pending is not None:
            out.append(" ")
            out_origins.append(pending)
            pending = None
        out.append(char)
        out_origins.append(origin)
    return NormalizedText("".join(out), tuple(out_origins))
