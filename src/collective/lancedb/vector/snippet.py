"""A snippet for a hit that only the vector search found.

Such a hit has no matching words to show. Its snippet is the chunk of the
body that was nearest to the query, cut from the text the search service
read for display: this module reads nothing itself.

A pure function: the text is plain and not escaped; ``highlight_html``
does that.
"""

from __future__ import annotations

from collective.lancedb.backend.records import DocumentText
from collective.lancedb.snippet.window import ELLIPSIS
from collective.lancedb.snippet.window import Snippet


def span_snippet(
    text: DocumentText, start: int, end: int, *, max_chars: int
) -> Snippet | None:
    """The body from ``start`` to ``end``, at most ``max_chars`` long.

    None when the span is not wholly inside the body that was read: the
    chunk lies behind the length the service reads. (The chunks a search
    uses carry the body version of the text that is read, so a span is of
    that text.) Nothing is shown in part, and never text from another
    place of the body than the chunk's.
    """
    body = text.body
    if max_chars < 1 or not 0 <= start < end <= len(body):
        return None
    shown = body[start : min(end, start + max_chars)]
    prefix = ELLIPSIS if start > 0 else ""
    suffix = ELLIPSIS if start + len(shown) < len(body) else ""
    return Snippet(
        text=prefix + shown + suffix,
        source="body",
        highlights=(),
        # Found by meaning: there is no word to mark.
        matched=False,
    )
