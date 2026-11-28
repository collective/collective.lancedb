"""Snippet windows and highlight positions.

Terms are searched as substrings of the normalized field, and the matches
are mapped back to the display text with the origins of the normalization,
so that a position always points at what is shown. Offsets are Unicode
code points (Python string indexes).

Pure functions: they read neither the backend, nor the catalog, nor the
request, and assume nothing about the safety of the text; escaping is the
job of ``highlight_html``.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.ast import positive_leaves
from collective.lancedb.text.normalize import normalize_with_origins

DEFAULT_LENGTH = 160
DEFAULT_MAX_HIGHLIGHTS = 10
ELLIPSIS = "\u2026"
SnippetSource = Literal["body", "title", "description"]
FIELD_ORDER: tuple[SnippetSource, ...] = ("body", "title", "description")

Range = tuple[int, int]


@dataclass(frozen=True)
class Snippet:
    """``text`` is plain text, not escaped; ``highlights`` are [start, end)
    ranges on it, in order of start."""

    text: str
    source: SnippetSource
    highlights: tuple[Range, ...]
    matched: bool
    omitted_highlights: int = 0
    truncated_highlights: bool = False


def highlight_terms(node: TextQuery) -> tuple[str, ...]:
    """The texts of the positive leaves, each once."""
    return tuple(dict.fromkeys(leaf.text for leaf in positive_leaves(node)))


def build_snippet(
    fields: Mapping[str, str],
    terms: Sequence[str],
    *,
    length: int = DEFAULT_LENGTH,
    max_highlights: int = DEFAULT_MAX_HIGHLIGHTS,
) -> Snippet:
    for source in FIELD_ORDER:
        display = fields.get(source) or ""
        matches = find_matches(display, terms)
        if matches:
            return _window(display, source, matches, length, max_highlights)
    return _head(fields, length)


def find_matches(display: str, terms: Sequence[str]) -> list[Range]:
    """Every occurrence of every term, overlapping ones included, as ranges
    on ``display``."""
    if not display:
        return []
    normalized = normalize_with_origins(display)
    text, origins = normalized.text, normalized.origins
    found: set[Range] = set()
    for term in terms:
        if not term:
            continue
        start = text.find(term)
        while start != -1:
            end = start + len(term)
            found.add((origins[start], _display_end(display, origins, end - 1)))
            start = text.find(term, start + 1)
    return sorted(found)


def _display_end(display: str, origins: Sequence[int], last: int) -> int:
    """The end, on ``display``, of the input chunk that output character
    ``last`` came from.

    A match covering part of an expanded character covers the whole
    character on the display side, so a range never has zero width or cuts
    a character.
    """
    origin = origins[last]
    end = len(display)
    for later in origins[last + 1 :]:
        if later > origin:
            end = later
            break
    # Terms are normalized, so they never end with whitespace; whitespace
    # dropped at the end of the field is not part of the match.
    while end > origin + 1 and display[end - 1].isspace():
        end -= 1
    return end


def _window(
    display: str,
    source: SnippetSource,
    matches: list[Range],
    length: int,
    max_highlights: int,
) -> Snippet:
    if len(display) <= length:
        start, prefix, suffix = 0, "", ""
    else:
        start = _densest_start(display, matches, length)
        prefix = ELLIPSIS if start > 0 else ""
        suffix = ELLIPSIS if start + length < len(display) else ""
    stop = start + length
    inside = [(s, e) for s, e in matches if start <= s and e <= stop]
    shown = inside[:max_highlights]
    shift = len(prefix) - start
    return Snippet(
        text=prefix + display[start:stop] + suffix,
        source=source,
        highlights=tuple((s + shift, e + shift) for s, e in shown),
        matched=True,
        omitted_highlights=len(matches) - len(inside),
        truncated_highlights=len(inside) > len(shown),
    )


def _densest_start(display: str, matches: list[Range], length: int) -> int:
    """The window start holding the most whole matches; the earlier one on
    a tie. The candidates are the match starts, kept inside the field."""
    best_start, best_count = 0, -1
    last_start = len(display) - length
    for candidate in sorted({min(s, last_start) for s, _ in matches}):
        count = sum(1 for s, e in matches if candidate <= s and e <= candidate + length)
        if count > best_count:
            best_start, best_count = candidate, count
    return best_start


def _head(fields: Mapping[str, str], length: int) -> Snippet:
    source: SnippetSource = "body"
    display = ""
    for name in FIELD_ORDER:
        if fields.get(name):
            source, display = name, fields[name]
            break
    text = display[:length] + (ELLIPSIS if len(display) > length else "")
    return Snippet(text=text, source=source, highlights=(), matched=False)
