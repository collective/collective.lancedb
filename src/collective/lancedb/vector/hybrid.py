"""Reciprocal rank fusion of a keyword ranking and a vector ranking.

Both rankings are made separately, each already reduced to one entry per
document and already authorized; this module only merges their order. The
scores of the two searches are not comparable, so only the ranks are used:

    score(uid) = sum over the lists that contain uid of 1 / (k + rank)

with ranks counted from 1 and no weights. Equal scores are ordered by uid,
so the same input always gives the same order.

This module imports neither Plone nor LanceDB.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic
from typing import Protocol
from typing import TypeVar

#: The constant of reciprocal rank fusion. Not a setting.
RRF_K = 60


class HasUid(Protocol):
    @property
    def uid(self) -> str: ...


H = TypeVar("H", bound=HasUid)


@dataclass(frozen=True)
class FusedHit(Generic[H]):
    hit: H
    score: float
    #: Rank in each list, from 1; None when the list does not have the uid.
    keyword_rank: int | None
    vector_rank: int | None


def fuse(
    keyword: Sequence[H], vector: Sequence[H], *, k: int = RRF_K
) -> list[FusedHit[H]]:
    """Merge two rankings; best first.

    For a document in both lists, the hit of the keyword list is kept. A
    uid twice in one list is an error: its rank would be ambiguous.
    """
    keyword_ranks = _ranks(keyword, "keyword")
    vector_ranks = _ranks(vector, "vector")
    hit_of = {hit.uid: hit for hit in vector}
    hit_of.update((hit.uid, hit) for hit in keyword)

    fused = []
    for uid, hit in hit_of.items():
        keyword_rank = keyword_ranks.get(uid)
        vector_rank = vector_ranks.get(uid)
        # Always added in the same order, so equal ranks give equal floats.
        score = 0.0
        if keyword_rank is not None:
            score += 1.0 / (k + keyword_rank)
        if vector_rank is not None:
            score += 1.0 / (k + vector_rank)
        fused.append(FusedHit(hit, score, keyword_rank, vector_rank))
    fused.sort(key=lambda item: (-item.score, item.hit.uid))
    return fused


def _ranks(hits: Sequence[HasUid], name: str) -> dict[str, int]:
    ranks: dict[str, int] = {}
    for rank, hit in enumerate(hits, start=1):
        if hit.uid in ranks:
            raise ValueError(f"uid {hit.uid!r} is twice in the {name} list")
        ranks[hit.uid] = rank
    return ranks
