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
from typing import Any
from typing import Generic

from collective.lancedb import reasons
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.embedding.provider import resolve_spec
from collective.lancedb.embedding.provider import shared_provider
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


# -- a site: may it answer? ---------------------------------------------------------


def search_unavailable_reason(site: Any) -> str | None:
    """Why ``site`` cannot answer a vector or hybrid search now; None when
    it can.

    Only searches ask this. Nothing is written, in the ZODB or elsewhere;
    the model is loaded if it is not, from local files only.
    """
    reason, _ = search_provider(site)
    return reason


def search_provider(site: Any) -> tuple[str | None, Any]:
    """(reason, provider): the reason as ``search_unavailable_reason`` gives
    it, and with no reason the loaded provider to embed the query with.

    The reasons are looked for in a fixed order. What an administrator
    decides comes first (not installed, turned off), then what the record
    alone tells (not built, another model), and only then what depends on
    this host (no thread count, a model that cannot be loaded).
    """
    from collective.lancedb.vector.availability import READY
    from collective.lancedb.vector.availability import contract_reason
    from collective.lancedb.vector.state import state_of
    from collective.lancedb.vector.vectorize import current_blocker
    from collective.lancedb.vector.vectorize import vector_settings

    enabled, model_id = vector_settings(site)
    blocker = current_blocker(enabled)
    if blocker in (reasons.VECTOR_NOT_INSTALLED, reasons.VECTOR_DISABLED):
        return blocker, None
    state = state_of(site)
    try:
        current = contract_of(resolve_spec(model_id))
    except UnknownModel:
        # Whatever is stored was not made with a model nobody knows.
        current = None
    if state is None:
        return reasons.CHUNKS_NOT_BUILT, None
    if current is None:
        if state.state != READY:
            return reasons.CHUNKS_NOT_BUILT, None
        return reasons.MODEL_MISMATCH, None
    reason = contract_reason(state.state, state.contract, current)
    if reason is not None:
        return reason, None
    if blocker is not None:
        return blocker, None
    try:
        # A request never downloads, and does not wait for a load that
        # another thread has in progress.
        provider = shared_provider(model_id, allow_download=False)
        if provider.state() != "loaded":
            provider.preload()
    except EmbeddingUnavailable as exc:
        return exc.reason, None
    return None, provider
