"""Looking up and running the post-ranking hook of hybrid search.

The hook is a multi-adapter of the site and the current request to
``IHybridReranker``. Without a request (a script) there is no hook, as
there is none when nothing is registered for the request's layers.

A hook that fails, or answers with anything but a reordering of what it
was given, leaves the fused order: the failure is logged and counted, and
the user gets the fused ranking. A conflict is raised, to retry the
request.

A hook may search the catalog the way the search page does; that search
is ranked without the hook. The mark is up from before the lookup until
the answer was read and checked, so a search from the adapter's factory
or from a generator the hook returns is caught as well.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextvars import ContextVar
from typing import Any

from ZODB.POSException import ConflictError
from zope.component import queryMultiAdapter
from zope.globalrequest import getRequest

from collective.lancedb.interfaces import IHybridReranker
from collective.lancedb.vector.hybrid import FusedHit
from collective.lancedb.vector.rerank import APPLIED
from collective.lancedb.vector.rerank import DISABLED
from collective.lancedb.vector.rerank import ERROR
from collective.lancedb.vector.rerank import INVALID
from collective.lancedb.vector.rerank import NOT_REGISTERED
from collective.lancedb.vector.rerank import RerankAnswer
from collective.lancedb.vector.rerank import RerankCandidate
from collective.lancedb.vector.rerank import Reranker
from collective.lancedb.vector.rerank import RerankQuery
from collective.lancedb.vector.rerank import checked_order
from collective.lancedb.vector.rerank import count_rerank

logger = logging.getLogger(__name__)

#: Up while a hook is looked up, run and its answer read.
_running: ContextVar[bool] = ContextVar("collective_lancedb_rerank", default=False)


def running() -> bool:
    """Whether this context is inside a hook."""
    return _running.get()


def reranker_for(site: Any, text: str, *, enabled: bool = True) -> Reranker:
    """The reranker of a hybrid search of ``site`` asked with ``text``.

    The hook is looked up only when the ranking calls it; with
    ``enabled=False`` it is not looked up at all.
    """

    def rerank(fused: Sequence[FusedHit[Any]]) -> RerankAnswer:
        if not enabled:
            return RerankAnswer(DISABLED)
        if _running.get():
            # A search made by the hook: ranked without it, not counted.
            return RerankAnswer(NOT_REGISTERED)
        token = _running.set(True)
        try:
            answer = _run(site, text, fused)
        finally:
            _running.reset(token)
        count_rerank(answer.status)
        return answer

    return rerank


def _run(site: Any, text: str, fused: Sequence[FusedHit[Any]]) -> RerankAnswer:
    request = getRequest()
    if request is None:
        return RerankAnswer(NOT_REGISTERED)
    try:
        # The factory runs here: its errors are the hook's.
        hook = queryMultiAdapter((site, request), IHybridReranker)
        if hook is None:
            return RerankAnswer(NOT_REGISTERED)
        # Made only for a hook: a site without one has no work here.
        candidates = tuple(
            RerankCandidate(
                uid=item.hit.uid,
                brain=item.hit.brain,
                fused_rank=rank,
                fused_score=item.score,
                keyword_rank=item.keyword_rank,
                vector_rank=item.vector_rank,
            )
            for rank, item in enumerate(fused, start=1)
        )
        answer = hook.rerank(RerankQuery(text), candidates)
        order = checked_order(answer, {candidate.uid for candidate in candidates})
    except ConflictError:
        raise
    except Exception as exc:
        # The type only: a message may carry text or paths.
        logger.warning("hybrid rerank ignored (%s; %s)", ERROR, type(exc).__name__)
        return RerankAnswer(ERROR)
    if order is None:
        logger.warning("hybrid rerank ignored (%s; %s)", INVALID, type(answer).__name__)
        return RerankAnswer(INVALID)
    return RerankAnswer(APPLIED, order)
