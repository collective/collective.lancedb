"""From the nearest chunks to the nearest documents.

This module imports neither Plone nor LanceDB.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from collective.lancedb.backend.records import VectorHit

#: Chunks read per round, as a multiple of the documents wanted.
CANDIDATE_FACTOR = 3
#: The most chunks read in one round.
MAX_CHUNK_CANDIDATES = 600
#: Rounds read before giving up on filling the page.
MAX_ROUNDS = 3


@dataclass(frozen=True)
class DocumentVectorHit:
    """A document, stood for by its chunk nearest to the query."""

    uid: str
    distance: float
    chunk_index: int
    #: Where that chunk is in the body.
    source_start: int
    source_end: int


def aggregate_by_uid(hits: Iterable[VectorHit]) -> list[DocumentVectorHit]:
    """One entry per document, nearest first.

    A document is as near as its nearest chunk (of equally near chunks, the
    first in the body): a long document is not ranked by how many chunks
    it has. Equally near documents are ordered by uid.
    """
    best: dict[str, VectorHit] = {}
    for hit in hits:
        known = best.get(hit.uid)
        if known is None or (hit.distance, hit.chunk_index) < (
            known.distance,
            known.chunk_index,
        ):
            best[hit.uid] = hit
    return [
        DocumentVectorHit(
            hit.uid, hit.distance, hit.chunk_index, hit.source_start, hit.source_end
        )
        for hit in sorted(best.values(), key=lambda hit: (hit.distance, hit.uid))
    ]
