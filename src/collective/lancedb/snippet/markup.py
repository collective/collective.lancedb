"""HTML from a snippet.

This is the one place that makes HTML from the content of users. Every
piece of the text is escaped first, and only then wrapped in ``<mark>``:
the other order would let a ``<script>`` in the body outside the marks
through as HTML.
"""

from __future__ import annotations

import html
from collections.abc import Sequence

_OPEN = "<mark>"
_CLOSE = "</mark>"


def highlight_html(text: str, ranges: Sequence[tuple[int, int]]) -> str:
    """Escape ``text`` and wrap the ranges in ``<mark>``.

    Overlapping and adjacent ranges become one mark, so marks never nest.
    Ranges reaching outside ``text`` are clamped and empty ones dropped
    rather than raising on a mistake of the caller.
    """
    parts: list[str] = []
    position = 0
    for start, end in _merge(ranges, len(text)):
        parts.append(html.escape(text[position:start]))
        parts.append(_OPEN + html.escape(text[start:end]) + _CLOSE)
        position = end
    parts.append(html.escape(text[position:]))
    return "".join(parts)


def _merge(ranges: Sequence[tuple[int, int]], size: int) -> list[tuple[int, int]]:
    clamped = sorted(
        (max(0, start), min(size, end))
        for start, end in ranges
        if max(0, start) < min(size, end)
    )
    merged: list[tuple[int, int]] = []
    for start, end in clamped:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
