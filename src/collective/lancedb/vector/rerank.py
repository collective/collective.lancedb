"""The post-ranking hook of hybrid search: what it is given and how its
answer is taken.

Another add-on may register an ``IHybridReranker`` (see
``collective.lancedb.interfaces``, the public place of the names below).
It is given the fused hybrid ranking, before the ranking is cut to a
page's depth, and answers with uids in a new order. It may only reorder:
the hits it leaves out follow in the fused order, and an answer that
names anything else is ignored as a whole.

This module imports neither Plone nor LanceDB; looking the hook up and
running it is ``collective.lancedb.search.rerank``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from collective.lancedb.vector.hybrid import FusedHit

#: What became of the hook for one ranking.
APPLIED = "applied"
#: No hook: none registered, no request, or a hybrid search run by the hook
#: itself.
NOT_REGISTERED = "not_registered"
#: Left out on purpose (``explain_site_search(..., rerank=False)``).
DISABLED = "disabled"
#: The hook failed; the fused order was kept.
ERROR = "error"
#: The hook's answer was not a reordering; the fused order was kept.
INVALID = "invalid"


@dataclass(frozen=True)
class RerankQuery:
    """The search the hook reorders."""

    #: The words as the search was asked: the ``text`` of @lancedb-search,
    #: or the searchable text the search page gave the catalog (after
    #: Plone prepared it). Not the text that was embedded.
    text: str


@dataclass(frozen=True)
class RerankCandidate:
    """One hit of the fused ranking; every one the user may find."""

    uid: str
    #: The catalog brain that passed the final authorization.
    brain: Any
    #: Its place in the fused ranking, from 1.
    fused_rank: int
    #: Its score in the fused ranking, before the hook: the ``fused_score``
    #: that explain shows. A hook that weighs the fusion against its own
    #: scores needs the value, as ranks alone lose how far apart two hits
    #: were (one found by both sides, one by a single side).
    fused_score: float
    #: Its place on each side, from 1; None when that side did not find it.
    keyword_rank: int | None
    vector_rank: int | None


@dataclass(frozen=True)
class RerankAnswer:
    """What the ranking does with the hook: ``order`` (uids put first) is
    given only with ``APPLIED``."""

    status: str
    order: tuple[str, ...] = ()


#: Given the fused hits, best first, it tells how to reorder them.
Reranker = Callable[[Sequence[FusedHit[Any]]], RerankAnswer]


def checked_order(answer: Any, uids: Collection[str]) -> tuple[str, ...] | None:
    """The uids of ``answer`` in its order, or None when it is not a
    reordering of some of ``uids``: not iterable, a string itself, an item
    that is not a string or not one of ``uids``, a uid twice.

    An exception raised while iterating ``answer`` (a generator's) is
    raised as it is: that is a failure of the hook, not of its answer.
    """
    if isinstance(answer, str | bytes):
        return None
    try:
        items = iter(answer)
    except TypeError:
        return None
    order = tuple(items)
    if not all(isinstance(uid, str) for uid in order):
        return None
    if len(set(order)) != len(order) or not set(order) <= set(uids):
        return None
    return order


#: How the hook ended in this process, for all its sites: answers used,
#: and answers ignored by reason (``ERROR``, ``INVALID``).
_counts_lock = threading.Lock()
#: A list so that it can be changed in place without ``global``.
_applied = [0]
_ignored: dict[str, int] = {}


def count_rerank(status: str) -> None:
    """Count one ending of the hook; a ranking without one is not counted."""
    with _counts_lock:
        if status == APPLIED:
            _applied[0] += 1
        elif status in (ERROR, INVALID):
            _ignored[status] = _ignored.get(status, 0) + 1


def rerank_counts() -> tuple[int, dict[str, int]]:
    """(answers used, answers ignored by reason) since the process started."""
    with _counts_lock:
        return _applied[0], dict(_ignored)


def clear_rerank_counts() -> None:
    """Start the counts again (tests)."""
    with _counts_lock:
        _applied[0] = 0
        _ignored.clear()
