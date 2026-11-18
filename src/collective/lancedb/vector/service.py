"""How deep vector and hybrid search look, and the order they return.

Vector and hybrid search answer for the first ``MAX_DEPTH`` results only.
Both sides are always read to the same depth, whatever page is asked for,
so that going from page to page never changes the order.

Negated words cannot be searched by meaning, and the other operators say
nothing to a vector: the text that is embedded is the positive words of
the query, in the order written.

This module imports neither Plone nor LanceDB.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.ast import positive_leaves
from collective.lancedb.vector.hybrid import H
from collective.lancedb.vector.hybrid import fuse

#: ``offset + limit`` may not go beyond this in vector and hybrid mode.
MAX_DEPTH = 100
#: Hits wanted from each side: one more, to tell whether there is a next page.
DEPTH = MAX_DEPTH + 1


class DepthExceeded(ValueError):
    """The page asked for lies beyond ``MAX_DEPTH``."""


@dataclass(frozen=True)
class Side(Generic[H]):
    """The authorized hits of one search, best first."""

    hits: Sequence[H]
    #: The search ran short of what was wanted without reading all its
    #: candidates: there may be more hits than these.
    truncated: bool


@dataclass(frozen=True)
class Ranking(Generic[H]):
    #: Best first; at most ``DEPTH``.
    hits: tuple[H, ...]
    #: The order was made from an incomplete side.
    truncated: bool


def fetch_depth(offset: int, limit: int) -> int:
    """The number of hits to collect from each side for this page.

    Always ``DEPTH``: a depth that followed the page would fuse different
    lists for different pages.
    """
    if offset + limit > MAX_DEPTH:
        raise DepthExceeded(
            f"vector and hybrid search return the first {MAX_DEPTH} results "
            f"only: offset + limit must not exceed {MAX_DEPTH}"
        )
    return DEPTH


def rank_vector(vector: Side[H]) -> Ranking[H]:
    """The order of vector mode: the vector side as it is."""
    return Ranking(tuple(vector.hits[:DEPTH]), vector.truncated)


def rank_hybrid(keyword: Side[H], vector: Side[H]) -> Ranking[H]:
    """The order of hybrid mode.

    A side that ran short is fused with the hits it has, and the result is
    marked: it is never passed off as the whole ranking.
    """
    fused = fuse(keyword.hits, vector.hits)
    return Ranking(
        tuple(item.hit for item in fused[:DEPTH]),
        keyword.truncated or vector.truncated,
    )


def has_negation(node: TextQuery) -> bool:
    """Whether the query excludes a word anywhere."""
    if isinstance(node, Not):
        return True
    if isinstance(node, All | AnyOf):
        return any(has_negation(child) for child in node.nodes)
    return False


def vector_text(node: TextQuery) -> str:
    """The text to embed for a query: its positive leaves, joined by spaces.

    Operators and quotes are left out; a leaf written twice counts once.
    """
    return " ".join(leaf.text for leaf in positive_leaves(node))
