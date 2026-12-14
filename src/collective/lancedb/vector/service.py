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

import logging
import threading
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import Any
from typing import Generic

from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.embedding.provider import resolve_spec
from collective.lancedb.embedding.provider import shared_provider
from collective.lancedb.search.dates import conditions_in
from collective.lancedb.search.dates import query_conditions
from collective.lancedb.search.dates import ranges_for
from collective.lancedb.security.acl import candidate_predicate
from collective.lancedb.security.authorizer import AUTH_CHUNK
from collective.lancedb.security.authorizer import MAX_CANDIDATES
from collective.lancedb.security.authorizer import AuthorizedHit
from collective.lancedb.security.authorizer import Authorizer
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.security.current import VersionsUnreadable
from collective.lancedb.security.current import current_versions
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.ast import positive_leaves
from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.vector.hybrid import H
from collective.lancedb.vector.hybrid import fuse
from collective.lancedb.vector.rerank import NOT_REGISTERED
from collective.lancedb.vector.rerank import Reranker
from collective.lancedb.vector.search import collect_vector

logger = logging.getLogger(__name__)

#: What the full-text index did with the hybrid ranking of the search page
#: in this process, for all its sites: rankings returned, and fallbacks to
#: the keyword ranking by reason. Counted where the index asks for the
#: ranking, so they count the index's work, not pages served.
_site_search_lock = threading.Lock()
#: A list so that it can be changed in place without ``global``.
_site_search_answered = [0]
_site_search_fallbacks: dict[str, int] = {}


def count_site_search(fallback: str | None) -> None:
    """Count one hybrid ranking of the search page: returned (no
    ``fallback``) or answered by keywords for ``fallback``."""
    with _site_search_lock:
        if fallback is None:
            _site_search_answered[0] += 1
        else:
            _site_search_fallbacks[fallback] = (
                _site_search_fallbacks.get(fallback, 0) + 1
            )


def site_search_counts() -> tuple[int, dict[str, int]]:
    """(rankings returned, fallbacks by reason) since the process started."""
    with _site_search_lock:
        return _site_search_answered[0], dict(_site_search_fallbacks)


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
    #: uid -> its fused score, for the hits of a hybrid ranking.
    scores: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    #: uid -> its place in the fused ranking, from 1, for the same hits.
    fused_ranks: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    #: What became of the post-ranking hook (``vector.rerank``); None in
    #: vector mode.
    rerank: str | None = None


def fetch_depth(
    offset: int, limit: int, *, names: tuple[str, str] = ("offset", "limit")
) -> int:
    """The number of hits to collect from each side for this page.

    Always ``DEPTH``: a depth that followed the page would fuse different
    lists for different pages. ``names`` are the caller's names of offset
    and limit, for the refusal.
    """
    if offset + limit > MAX_DEPTH:
        raise DepthExceeded(
            f"vector and hybrid search return the first {MAX_DEPTH} results "
            f"only: {names[0]} + {names[1]} must not exceed {MAX_DEPTH}"
        )
    return DEPTH


def rank_vector(vector: Side[H]) -> Ranking[H]:
    """The order of vector mode: the vector side as it is."""
    return Ranking(tuple(vector.hits[:DEPTH]), vector.truncated)


def rank_hybrid(
    keyword: Side[H],
    vector: Side[H],
    *,
    cut: bool = True,
    rerank: Reranker | None = None,
) -> Ranking[H]:
    """The order of hybrid mode.

    A side that ran short is fused with the hits it has, and the result is
    marked: it is never passed off as the whole ranking. With ``cut`` the
    ranking ends at ``DEPTH``, as a page of results may go no deeper;
    without it every hit of both sides is kept, for a caller that lists
    all of them.

    ``rerank`` is given every fused hit before the cut, so that it may
    raise a hit from below it. The hits it puts first come first; the
    others follow in the fused order. Their scores and fused ranks stay
    those of the fusion.
    """
    fused = fuse(keyword.hits, vector.hits)
    fused_ranks = {item.hit.uid: rank for rank, item in enumerate(fused, start=1)}
    status = NOT_REGISTERED
    if rerank is not None:
        answer = rerank(tuple(fused))
        status = answer.status
        if answer.order:
            first = set(answer.order)
            by_uid = {item.hit.uid: item for item in fused}
            fused = [by_uid[uid] for uid in answer.order] + [
                item for item in fused if item.hit.uid not in first
            ]
    kept = fused[:DEPTH] if cut else fused
    return Ranking(
        tuple(item.hit for item in kept),
        keyword.truncated or vector.truncated,
        MappingProxyType({item.hit.uid: item.score for item in kept}),
        MappingProxyType({item.hit.uid: fused_ranks[item.hit.uid] for item in kept}),
        status,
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


def search_unavailable_reason(site: Any, *, load: bool = False) -> str | None:
    """Why ``site`` cannot answer a vector or hybrid search now; None when
    it can.

    Nothing is written, in the ZODB or elsewhere. By default the model is
    not loaded either: a model that is not loaded yet is reported as
    ``embedding_unavailable``, so that asking is cheap (the status page).
    With ``load=True`` it is loaded when it is not, from local files only,
    which can take long; a search does that.
    """
    reason, _ = search_provider(site, load=load)
    return reason


def search_provider(site: Any, *, load: bool = False) -> tuple[str | None, Any]:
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
            if not load:
                return reasons.EMBEDDING_UNAVAILABLE, None
            provider.preload()
    except EmbeddingUnavailable as exc:
        return exc.reason, None
    return None, provider


# -- the ranked hits ------------------------------------------------------------------

#: The modes answered here.
VECTOR = "vector"
HYBRID = "hybrid"


class RankingRefused(Exception):
    """A vector or hybrid search cannot be answered; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _AuthorizationFailed(Exception):
    """Carries an error of the final authorization past the conversion of
    the backend's errors: it is never a reason of the backend."""

    def __init__(self, error: Exception) -> None:
        super().__init__(type(error).__name__)
        self.error = error


class _Guarded:
    """The authorizer, with its backend errors kept apart."""

    def __init__(self, authorizer: Authorizer) -> None:
        self._authorizer = authorizer

    def authorize(self, uids: Sequence[str], *, filters: Mapping[str, Any]) -> Any:
        try:
            return self._authorizer.authorize(uids, filters=filters)
        except BackendError as exc:
            raise _AuthorizationFailed(exc) from exc


@dataclass(frozen=True)
class HitDetail:
    """What placed one hit of a ranking. Ranks count from 1 among the
    authorized hits of their side; None when the side does not have it."""

    keyword_rank: int | None
    vector_rank: int | None
    #: The distance of its nearest current chunk.
    vector_distance: float | None
    #: Its score in the fused ranking (hybrid only).
    fused_score: float | None
    #: Its place in the fused ranking, from 1, before the post-ranking hook
    #: (hybrid only).
    fused_rank: int | None = None


@dataclass(frozen=True)
class RankedHits:
    #: Authorized hits, best first; at most ``DEPTH``, or both sides whole
    #: when the ranking was not cut.
    hits: tuple[AuthorizedHit, ...]
    #: uid -> where its nearest chunk is in the body, for the hits that
    #: only the vector side found. The others get their snippet from the
    #: matching words.
    spans: Mapping[str, tuple[int, int]]
    #: A side ran short of hits without having read everything.
    truncated: bool
    #: uid -> what placed it, for every hit.
    details: Mapping[str, HitDetail] = field(
        default_factory=lambda: MappingProxyType({})
    )
    #: What became of the post-ranking hook (``vector.rerank``); None in
    #: vector mode.
    rerank: str | None = None


def rank_candidates(
    backend: LanceBackend,
    authorizer: Authorizer,
    *,
    documents: TableName,
    chunks: TableName,
    site_id: str,
    tokens: Tokens,
    mode: str,
    node: TextQuery | None,
    filters: Mapping[str, Any],
    provider: Any,
    current: CurrentVersions,
    text: str | None = None,
    keyword_result: FullTextResult | None = None,
    cut: bool = True,
    ranges: tuple[DateRange, ...] = (),
    rerank: Reranker | None = None,
) -> RankedHits:
    """The ranked hits of a vector or hybrid search.

    A vector search is asked with ``text``, a sentence that is embedded as
    it is (trimmed): nothing in it is an operator. A hybrid search is
    asked with ``node``, the parsed query that its keyword side answers;
    the words of that query are what is embedded.

    Both sides are read with the user's ACL tokens and every hit went
    through the final authorization. Raises ``RankingRefused`` with the
    reason when the search cannot be answered: a hybrid search is never
    answered from one side alone.

    ``ranges`` narrow the vector side's chunks by the dates asked for; the
    final authorization applies the dates again. ``keyword_result`` is the
    full-text answer to ``node`` when the caller has read it already.
    ``cut=False`` keeps both sides whole (see ``rank_hybrid``).
    ``rerank`` is the post-ranking hook of a hybrid search (see
    ``rank_hybrid``); spans and details are made for the hits it leaves.

    Only the backend's own errors and the embedding become a refusal. The
    errors of the final authorization and ``VersionsUnreadable`` are
    raised as they are: the caller may answer an unavailable vector
    search otherwise, never a search it could not authorize or check.
    """
    if mode not in (VECTOR, HYBRID):
        raise ValueError(f"not a vector mode: {mode!r}")
    if mode == VECTOR:
        if text is None:
            raise ValueError("a vector search is asked with its text")
        sentence = text.strip()
    else:
        if node is None:
            raise ValueError("a hybrid search is asked with its parsed query")
        if has_negation(node):
            # A word cannot be excluded by meaning.
            raise RankingRefused(reasons.UNSUPPORTED_SYNTAX)
        sentence = vector_text(node)
    try:
        query = provider.embed_query(sentence)
    except ConflictError:
        raise
    except EmbeddingUnavailable as exc:
        raise RankingRefused(exc.reason) from exc
    except Exception as exc:
        raise RankingRefused(reasons.EMBEDDING_UNAVAILABLE) from exc
    predicate = candidate_predicate(site_id, tokens)
    guarded: Any = _Guarded(authorizer)
    try:
        found = collect_vector(
            backend,
            guarded,
            chunks,
            candidate_predicate(site_id, tokens, ranges=ranges),
            query=query,
            filters=filters,
            wanted=DEPTH,
            current=current,
        )
        vector = Side(found.hits, found.truncated)
        keyword_hits: Sequence[AuthorizedHit] = ()
        if mode == VECTOR:
            ranking = rank_vector(vector)
            keyword_uids: frozenset[str] = frozenset()
        else:
            assert node is not None
            keyword = _keyword_side(
                backend,
                guarded,
                documents,
                predicate,
                node,
                filters,
                current,
                keyword_result,
            )
            ranking = rank_hybrid(keyword, vector, cut=cut, rerank=rerank)
            keyword_hits = keyword.hits
            keyword_uids = frozenset(hit.uid for hit in keyword.hits)
    except ConflictError:
        raise
    except _AuthorizationFailed as failed:
        raise failed.error from None
    except BackendError as exc:
        raise RankingRefused(reasons.reason_for_error(exc)) from exc
    return RankedHits(
        hits=ranking.hits,
        spans=MappingProxyType(
            {
                hit.uid: found.spans[hit.uid]
                for hit in ranking.hits
                if hit.uid not in keyword_uids and hit.uid in found.spans
            }
        ),
        truncated=ranking.truncated,
        details=_details(ranking, keyword_hits, found),
        rerank=ranking.rerank,
    )


def _details(
    ranking: Ranking[AuthorizedHit],
    keyword: Sequence[AuthorizedHit],
    vector: Any,
) -> Mapping[str, HitDetail]:
    keyword_ranks = {hit.uid: rank for rank, hit in enumerate(keyword, start=1)}
    vector_ranks = {hit.uid: rank for rank, hit in enumerate(vector.hits, start=1)}
    return MappingProxyType(
        {
            hit.uid: HitDetail(
                keyword_rank=keyword_ranks.get(hit.uid),
                vector_rank=vector_ranks.get(hit.uid),
                vector_distance=vector.distances.get(hit.uid),
                fused_score=ranking.scores.get(hit.uid),
                fused_rank=ranking.fused_ranks.get(hit.uid),
            )
            for hit in ranking.hits
        }
    )


def _keyword_side(
    backend: LanceBackend,
    authorizer: FinalAuthorizer,
    documents: TableName,
    predicate: Any,
    node: TextQuery,
    filters: Mapping[str, Any],
    current: CurrentVersions,
    given: FullTextResult | None = None,
) -> Side[AuthorizedHit]:
    """The authorized keyword matches, best first, up to ``DEPTH``.

    The matches are the index path's own (``given`` when the caller read
    them already). They are authorized a page at a time until there are
    enough, none are left, or as many were asked of the catalog as one
    search may ask.
    """
    result = (
        given
        if given is not None
        else backend.match_uids(documents, predicate, node, current=current)
    )
    if not result.complete:
        raise RankingRefused(result.reason or reasons.INCOMPLETE)
    ranked = sorted(result.ranks, key=lambda uid: (result.ranks[uid], uid))
    hits: list[AuthorizedHit] = []
    asked = 0
    while asked < min(len(ranked), MAX_CANDIDATES) and len(hits) < DEPTH:
        page = ranked[asked : min(asked + AUTH_CHUNK, MAX_CANDIDATES)]
        hits.extend(authorizer.authorize(page, filters=filters))
        asked += len(page)
    return Side(hits[:DEPTH], truncated=len(hits) < DEPTH and asked < len(ranked))


def ranked_hits(
    handle: Any,
    catalog: Any,
    request: Any,
    parsed: Any,
    tokens: Tokens,
    *,
    rerank: Reranker | None = None,
) -> RankedHits:
    """The ranked hits for a search request in mode vector or hybrid.

    ``handle`` is the site's search handle, ``request`` the service's
    request and ``parsed`` its parsed text (None for mode vector, whose
    text is embedded as it is and not parsed). When the search cannot be
    answered the reason is declared and ``SearchUnavailable`` is raised;
    it is never answered as a keyword search instead. ``rerank`` is the
    post-ranking hook of a hybrid search.
    """
    from Acquisition import aq_inner
    from Acquisition import aq_parent

    from collective.lancedb.declare import declare
    from collective.lancedb.search.service import SearchUnavailable
    from collective.lancedb.site import refresh_extra_table

    def refuse(reason: str) -> SearchUnavailable:
        declare(reason)
        return SearchUnavailable(reason)

    plain = request.mode == VECTOR
    if not plain and has_negation(parsed.node):
        raise refuse(reasons.UNSUPPORTED_SYNTAX)
    site = aq_parent(aq_inner(catalog))
    # The search loads the model if this process has not yet.
    reason, provider = search_provider(site, load=True)
    if reason is not None:
        raise refuse(reason)
    chunks = chunks_table_name(handle.site_id)
    try:
        # The writer publishes no version of the chunks table: this
        # process's handle of it is brought up to date by time.
        refresh_extra_table(handle, chunks)
    except ConflictError:
        raise
    except BackendError as exc:
        raise refuse(reasons.reason_for_error(exc)) from exc
    try:
        current = current_versions(site)
    except ConflictError:
        raise
    except VersionsUnreadable as exc:
        raise refuse(reasons.LANCE_ERROR) from exc
    try:
        ranked = rank_candidates(
            handle.backend,
            FinalAuthorizer(catalog),
            documents=handle.table,
            chunks=chunks,
            site_id=handle.site_id,
            tokens=tokens,
            mode=request.mode,
            node=None if plain else parsed.node,
            filters=request.filters,
            provider=provider,
            current=current,
            text=request.text if plain else None,
            ranges=ranges_for(conditions_in(request.filters), catalog),
            rerank=None if plain else rerank,
        )
    except RankingRefused as exc:
        raise refuse(exc.reason) from exc
    except VersionsUnreadable as exc:
        # Nothing is answered when the current bodies cannot be told.
        raise refuse(reasons.LANCE_ERROR) from exc
    except BackendError as exc:
        # Raised by the authorization (rank_candidates keeps it apart from
        # its own backend's): refused with its reason, as before.
        raise refuse(reasons.reason_for_error(exc)) from exc
    return ranked


def site_ranked_hits(
    handle: Any,
    catalog: Any,
    site: Any,
    query: Mapping[str, Any],
    node: TextQuery,
    tokens: Tokens,
    keyword: FullTextResult,
    current: CurrentVersions,
    *,
    rerank: Reranker | None = None,
) -> tuple[RankedHits | None, str | None]:
    """The hybrid ranking of a search of the site's search page:
    ``(ranked, None)``, or ``(None, reason)`` when it is to be answered
    with the keyword ranking instead.

    ``catalog`` is the restricted catalog that asked the full-text index,
    ``query`` the query it asked with and ``keyword`` the complete
    full-text answer already read. Every hit went through the conditions
    of ``query`` before it was ranked (``QueryAuthorizer``), and both sides
    are kept whole: the catalog lists all of them. ``rerank`` is the
    post-ranking hook.

    Only an unavailable vector search falls back here, and nothing is
    declared for it: the keyword answer is a whole answer. An error of the
    authorization or of the body versions is raised; the full-text index
    answers by keywords for any but ``ConflictError`` and
    ``VersionsUnreadable``.
    """
    from collective.lancedb.security.authorizer import QueryAuthorizer
    from collective.lancedb.site import refresh_extra_table

    if has_negation(node):
        return None, reasons.UNSUPPORTED_SYNTAX
    # The search loads the model if this process has not yet.
    reason, provider = search_provider(site, load=True)
    if reason is not None:
        return None, reason
    chunks = chunks_table_name(handle.site_id)
    try:
        # The writer publishes no version of the chunks table: this
        # process's handle of it is brought up to date by time.
        refresh_extra_table(handle, chunks)
    except ConflictError:
        raise
    except BackendError as exc:
        reason = reasons.reason_for_error(exc)
        logger.warning("site search answered by keywords (%s)", reason)
        return None, reason
    try:
        ranked = rank_candidates(
            handle.backend,
            QueryAuthorizer(catalog, query),
            documents=handle.table,
            chunks=chunks,
            site_id=handle.site_id,
            tokens=tokens,
            mode=HYBRID,
            node=node,
            filters={},
            provider=provider,
            current=current,
            keyword_result=keyword,
            cut=False,
            # The dates the page's query asks for, read as its catalog
            # reads them.
            ranges=ranges_for(query_conditions(query, catalog), catalog),
            rerank=rerank,
        )
    except RankingRefused as exc:
        if reasons.kind(exc.reason) == "availability":
            logger.warning("site search answered by keywords (%s)", exc.reason)
        return None, exc.reason
    return ranked, None
