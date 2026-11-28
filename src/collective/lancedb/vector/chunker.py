"""Cut the body of a document into chunks that fit the embedding model.

Sizes are counted in tokens of the model's tokenizer, not in characters:
the number of characters per token varies between languages and between
documents, and a chunk over the model's limit would lose its end without
any error. The budget comes from the tokenizer (``passage_budget``).

Sentences are packed into the budget and a chunk ends right after the last
sentence end inside it, unless that sentence end is in the first 70% of the
budget; then, and for a sentence longer than the budget, the chunk ends at
the token window. Chunks do not overlap.

A cut-out string can tokenize into more tokens than the same characters
did inside the document, so every chunk is counted again on its own and
shortened until it fits, and all chunks are counted once more on the way
out.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from itertools import accumulate

from collective.lancedb.embedding.interfaces import TokenBoundaries

#: Recorded in the embedding contract: chunks made by another method are
#: not mixed with these.
CHUNKER_VERSION = "sentence-1"
#: A sentence end before this share of the budget is not used as a cut.
MIN_CUT_RATIO = 0.7
#: Chunks beyond this number are not made; ``split`` says so.
MAX_CHUNKS_PER_DOCUMENT = 256

# Sentence ends: ideographic full stop, fullwidth and ASCII ".", "!", "?".
_TERMINATORS = "\u3002\uff01\uff1f.!?"
# Closing brackets and quotes right after a sentence end belong to it.
_CLOSERS = (
    ")]}\"'"
    "\u300d\u300f\u3011\u3015\u3009\u300b"  # corner and lenticular brackets
    "\uff09\uff3d\uff5d"  # fullwidth ) ] }
    "\u201d\u2019\u00bb"  # curly quotes, guillemet
)
_SENTENCE_END_RE = re.compile(f"[{re.escape(_TERMINATORS)}]+[{re.escape(_CLOSERS)}]*")


class ChunkBudgetExceeded(RuntimeError):
    """A chunk, counted on its own, is over the token budget.

    Embedding it would drop its end silently, so the document is refused.
    """


@dataclass(frozen=True)
class Chunk:
    index: int
    #: Character positions in the text that was split.
    source_start: int
    source_end: int
    #: Counted on the cut-out string.
    token_count: int


def sentence_ends(text: str) -> list[int]:
    """The positions right after each sentence end, in ascending order.

    A period between two digits is not a sentence end. There are no other
    rules (abbreviations, line breaks).
    """
    ends = []
    for match in _SENTENCE_END_RE.finditer(text):
        start, end = match.span()
        if (
            match.group() == "."
            and start > 0
            and end < len(text)
            and text[start - 1].isdigit()
            and text[end].isdigit()
        ):
            continue
        ends.append(end)
    return ends


def split(text: str, boundaries: TokenBoundaries) -> tuple[list[Chunk], bool]:
    """Return the chunks of ``text`` and whether the chunk limit cut it.

    Text without any token (empty, white space only) gives no chunks. When
    the second value is true, the text after the last chunk is not covered.
    """
    budget = boundaries.passage_budget()
    if budget < 1:
        raise ValueError(f"the token budget must be at least 1, not {budget}")
    # Token ends as a non-decreasing list, so that positions can be bisected
    # even when a tokenizer reports overlapping spans.
    token_ends = list(accumulate((end for _, end in boundaries.offsets(text)), max))
    cutter = _Cutter(text, boundaries, budget, token_ends, sentence_ends(text))

    spans: list[tuple[int, int, int]] = []
    position = 0
    truncated = False
    while True:
        first = bisect_right(token_ends, position)
        if first >= len(token_ends):
            break
        if len(spans) >= MAX_CHUNKS_PER_DOCUMENT:
            truncated = True
            break
        start = _skip_space(text, position)
        end, count = cutter.cut(start, first)
        spans.append((start, end, count))
        position = end

    if not truncated:
        _join_symbol_tail(text, boundaries, budget, spans)

    chunks = []
    for index, (start, end, _) in enumerate(spans):
        # Counted again here, whatever the cutting above concluded.
        count = boundaries.count(text[start:end])
        if count > budget:
            raise ChunkBudgetExceeded(
                f"chunk {index} has {count} tokens; the budget is {budget}"
            )
        chunks.append(Chunk(index, start, end, count))
    return chunks, truncated


class _Cutter:
    def __init__(
        self,
        text: str,
        boundaries: TokenBoundaries,
        budget: int,
        token_ends: list[int],
        ends_of_sentences: list[int],
    ) -> None:
        self._text = text
        self._boundaries = boundaries
        self._budget = budget
        self._token_ends = token_ends
        self._sentence_ends = ends_of_sentences
        # The epsilon keeps a product like 0.7 * 10 from rounding up to 8.
        self._min_tokens = max(1, math.ceil(budget * MIN_CUT_RATIO - 1e-9))

    def cut(self, start: int, first: int) -> tuple[int, int]:
        """The end of the chunk that starts at ``start``, and its tokens.

        ``first`` is the index of the first token that is not yet in a
        chunk. The end is trimmed of white space.
        """
        total = len(self._token_ends)
        # Exclusive index of the last token of the window.
        last = min(first + self._budget, total)
        earliest = self._token_ends[min(first + self._min_tokens, total) - 1]
        while last > first:
            if last == total:
                end = len(self._text)
            else:
                end = self._sentence_cut(earliest, self._token_ends[last - 1])
            end = _strip_end(self._text, start, end)
            count = self._boundaries.count(self._text[start:end])
            if count <= self._budget:
                return end, count
            # Shorten by as many tokens as the cut-out string is over.
            inside = bisect_right(self._token_ends, end)
            last = min(last, inside) - max(1, count - self._budget)
        return self._cut_inside_token(start, self._token_ends[first])

    def _sentence_cut(self, earliest: int, window_end: int) -> int:
        """The last sentence end in the window, or the end of the window."""
        index = bisect_right(self._sentence_ends, window_end) - 1
        if index >= 0 and self._sentence_ends[index] >= earliest:
            return self._sentence_ends[index]
        return window_end

    def _cut_inside_token(self, start: int, token_end: int) -> tuple[int, int]:
        """Cut by characters when one token alone does not fit.

        At least one character is taken, so that the cutting always moves
        on; whether that fits is checked on the way out.
        """
        end = start + 1
        count = self._boundaries.count(self._text[start:end])
        while end < token_end:
            longer = self._boundaries.count(self._text[start : end + 1])
            if longer > self._budget:
                break
            end, count = end + 1, longer
        return end, count


def _join_symbol_tail(
    text: str,
    boundaries: TokenBoundaries,
    budget: int,
    spans: list[tuple[int, int, int]],
) -> None:
    """Join a last chunk without letters or digits to the one before it.

    Only when the joined chunk still fits: a few closing symbols are not
    worth a vector of their own, but the budget comes first.
    """
    if len(spans) < 2:
        return
    start, end, _ = spans[-1]
    if any(character.isalnum() for character in text[start:end]):
        return
    previous_start = spans[-2][0]
    count = boundaries.count(text[previous_start:end])
    if count <= budget:
        spans[-2:] = [(previous_start, end, count)]


def _skip_space(text: str, position: int) -> int:
    while position < len(text) and text[position].isspace():
        position += 1
    return position


def _strip_end(text: str, start: int, end: int) -> int:
    while end > start and text[end - 1].isspace():
        end -= 1
    return end
