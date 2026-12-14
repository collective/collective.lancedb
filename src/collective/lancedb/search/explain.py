"""What placed the results of the site's search page: a public Python API
(beta; its form may still change before 1.0), for a screen for managers
or a script. ``docs/vector.md`` lists the fields.

``explain_site_search`` runs the page's catalog query once, as the
calling user, and tells for each document it returned its keyword rank
and score, its vector rank and distance, and its fused score. Only the
documents the restricted catalog returned get values: nothing is told
about a document the user may not see, not even that it exists. The
values come from that one search; nothing is searched again. With
``rerank=False`` the post-ranking hook (``IHybridReranker``) is left out,
to compare the answer with and without it.

A call explains the whole answer, so it is heavy: not for every
visitor's search. The values are for comparing; they are not stable
across versions of the model, the tokenizer or LanceDB. This package
offers them neither over REST nor on a page of its own; an add-on that
shows them decides who may see them.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.text.fulltext import KeywordScore

#: What a call leaves out of the query: the page and the limit (the whole
#: answer is explained).
DROPPED = ("b_start", "b_size", "sort_limit")


@dataclass(frozen=True)
class SearchExplanation:
    uid: str
    #: Its place in the answer, from 1.
    final_rank: int
    #: "fused" (in the fused ranking), "keyword_rest" (a keyword match
    #: after it) or "keyword" (a keyword answer).
    part: str
    #: Its rank among the keyword matches the user was given, from 1.
    keyword_rank: int | None
    #: Its rank among the keyword hits the fusion used, from 1.
    rrf_keyword_rank: int | None
    #: (ICU words matched, best BM25 score, ngram words matched, best ngram
    #: score), as the full-text search had them. BM25 is computed over the
    #: whole table.
    keyword_score: KeywordScore | None
    #: Its rank among the vector hits the fusion used, from 1.
    vector_rank: int | None
    #: The distance of its nearest chunk of the current body.
    vector_distance: float | None
    #: Its score in the fused ranking. It stays the fusion's after the
    #: post-ranking hook: the answer's order then need not follow it.
    fused_score: float | None
    #: Its place in the fused ranking, from 1, before the post-ranking
    #: hook ("fused" only).
    fused_rank: int | None = None


@dataclass(frozen=True)
class SearchExplanationResult:
    #: "hybrid", or "keyword" (fallen back, or not asked for hybrid).
    mode: str
    #: Why a search asked for hybrid was answered by keywords.
    fallback_reason: str | None
    #: Why the search was refused; then there are no items.
    refused_reason: str | None
    #: In the order of the answer.
    items: tuple[SearchExplanation, ...]
    #: What became of the post-ranking hook: "applied", "not_registered"
    #: (none, or no request), "disabled", "error" or "invalid"; None for a
    #: keyword answer.
    rerank: str | None = None


class _Collector:
    """What the full-text index tells about the one search of a call."""

    def __init__(self, site_path: tuple[str, ...], *, rerank: bool = True) -> None:
        self.site_path = site_path
        #: Whether the index runs the post-ranking hook.
        self.rerank = rerank
        self.written = False
        self.keyword: FullTextResult | None = None
        self.ranked: Any = None
        self.fallback_reason: str | None = None
        self.refused_reason: str | None = None

    def write(
        self,
        *,
        keyword: FullTextResult | None = None,
        ranked: Any = None,
        fallback_reason: str | None = None,
        refused_reason: str | None = None,
    ) -> None:
        if self.written:
            # One call, one search: a second one would mix two answers.
            raise RuntimeError("the full-text index answered twice")
        self.written = True
        self.keyword = keyword
        self.ranked = ranked
        self.fallback_reason = fallback_reason
        self.refused_reason = refused_reason


#: Set by explain_site_search only, for the time of its call. Neither a
#: request nor a form can set it.
_collecting: ContextVar[_Collector | None] = ContextVar(
    "collective_lancedb_explain", default=None
)


def collector_for(site: Any) -> _Collector | None:
    """The collector of the running call for ``site``, or None: the index
    makes no explanation then."""
    found = _collecting.get()
    if found is None or site is None:
        return None
    if tuple(site.getPhysicalPath()) != found.site_path:
        return None
    return found


def explain_site_search(
    site: Any, query: Mapping[str, Any], rerank: bool = True
) -> SearchExplanationResult:
    """Run the catalog ``query`` of the search page (as ``@@search`` makes
    it) for the current user, and explain its whole answer.

    The page and the limit are left out, so every result is explained: a
    word found in many documents makes many brains. ``rerank=False``
    leaves the post-ranking hook out.
    """
    catalog = site.portal_catalog
    conditions = {key: value for key, value in query.items() if key not in DROPPED}
    collector = _Collector(tuple(site.getPhysicalPath()), rerank=rerank)
    token = _collecting.set(collector)
    try:
        brains = list(catalog.searchResults(**conditions))
        return _explained(collector, [brain.UID for brain in brains])
    finally:
        _collecting.reset(token)


class NotExplained(ValueError):
    """The answer did not come from the full-text index of this add-on:
    there is nothing to explain it with."""


def _explained(collector: _Collector, uids: list[str]) -> SearchExplanationResult:
    if collector.refused_reason is not None:
        return SearchExplanationResult("keyword", None, collector.refused_reason, ())
    if not collector.written or collector.keyword is None:
        if uids:
            # No full-text search, or another index answered: the results
            # carry no evidence of the current bodies.
            raise NotExplained("the full-text index did not answer this query")
        return SearchExplanationResult("keyword", None, None, ())
    keyword = collector.keyword
    ranks: Mapping[str, int] = keyword.ranks if keyword is not None else {}
    scores: Mapping[str, KeywordScore] = keyword.scores if keyword is not None else {}
    given = set(uids)
    # Counted again among the matches the user was given: the ranks before
    # the authorization would tell how many others were in between.
    keyword_ranks = {
        uid: rank
        for rank, uid in enumerate(
            sorted((uid for uid in ranks if uid in given), key=ranks.__getitem__),
            start=1,
        )
    }
    ranked = collector.ranked
    details = ranked.details if ranked is not None else {}
    items = []
    for position, uid in enumerate(uids, start=1):
        detail = details.get(uid)
        if detail is None and uid not in ranks:
            # The index answers with these uids only.
            raise NotExplained("a result the full-text index did not give")
        if ranked is None:
            part = "keyword"
        else:
            part = "fused" if detail is not None else "keyword_rest"
        items.append(
            SearchExplanation(
                uid=uid,
                final_rank=position,
                part=part,
                keyword_rank=keyword_ranks.get(uid),
                rrf_keyword_rank=detail.keyword_rank if detail else None,
                keyword_score=scores.get(uid),
                vector_rank=detail.vector_rank if detail else None,
                vector_distance=detail.vector_distance if detail else None,
                fused_score=detail.fused_score if detail else None,
                fused_rank=detail.fused_rank if detail else None,
            )
        )
    return SearchExplanationResult(
        "hybrid" if ranked is not None else "keyword",
        collector.fallback_reason,
        None,
        tuple(items),
        ranked.rerank if ranked is not None else None,
    )
