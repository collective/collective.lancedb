"""From the nearest chunks to the nearest documents the searcher may see.

The chunks table is asked for the nearest chunks; they are put together
by document, and the documents go through the final authorization. What
the restricted catalog does not return is dropped without a trace: neither
the uids nor their number appear in the result or in a log.

This module imports no LanceDB, and of the catalog only the final
authorization it is handed.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import Any

from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.security.authorizer import AuthorizedHit
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions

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


@dataclass(frozen=True)
class Candidates:
    """The authorized documents nearest to a query."""

    #: Nearest first.
    hits: tuple[AuthorizedHit, ...]
    #: uid -> where the document's nearest chunk is in its body.
    spans: Mapping[str, tuple[int, int]]
    #: Fewer than wanted were found and not every chunk was read: there
    #: may be more.
    truncated: bool
    #: uid -> the distance of the document's nearest chunk (of its current
    #: body: other chunks are no candidates).
    distances: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))


def collect_vector(
    backend: LanceBackend,
    authorizer: FinalAuthorizer,
    table: TableName,
    predicate: Predicate,
    *,
    query: Sequence[float],
    filters: Mapping[str, Any],
    wanted: int,
    current: CurrentVersions,
) -> Candidates:
    """Up to ``wanted`` authorized documents nearest to ``query``.

    ``query`` is the embedded search text; nothing is embedded here. When
    the authorization leaves too few documents, more chunks are read, for
    at most ``MAX_ROUNDS`` rounds. After each round the documents are put
    together again from every chunk read so far.
    """
    if wanted < 1:
        raise ValueError("wanted must be 1 or more")
    per_round = min(wanted * CANDIDATE_FACTOR, MAX_CHUNK_CANDIDATES)
    chunks: list[VectorHit] = []
    #: uid -> its hit, or None when the catalog did not return it. Every
    #: uid is asked once.
    answers: dict[str, AuthorizedHit | None] = {}
    documents: list[DocumentVectorHit] = []
    exhausted = False
    #: Chunks read so far, the dropped ones included: where the next page
    #: starts.
    read = 0
    for _ in range(MAX_ROUNDS):
        page = backend.search_vector(
            table, predicate, query, limit=per_round, offset=read
        )
        read += len(page.hits)
        # A chunk of another body than the current one is no candidate,
        # dropped before the chunks of a document are put together
        # (see ``security.current``): a stale nearest chunk never ranks its document.
        chunks.extend(
            hit
            for hit in page.hits
            if current.accepts(hit.uid, hit.body_version, hit.body_contract)
        )
        exhausted = page.exhausted
        documents = aggregate_by_uid(chunks)
        new = [document.uid for document in documents if document.uid not in answers]
        answers.update(dict.fromkeys(new))
        for hit in authorizer.authorize(new, filters=filters):
            answers[hit.uid] = hit
        if exhausted or _count(answers) >= wanted:
            break
    found = [
        (document, answer)
        for document in documents
        if (answer := answers.get(document.uid)) is not None
    ]
    return Candidates(
        hits=tuple(answer for _, answer in found[:wanted]),
        spans=MappingProxyType(
            {
                document.uid: (document.source_start, document.source_end)
                for document, _ in found[:wanted]
            }
        ),
        truncated=len(found) < wanted and not exhausted,
        distances=MappingProxyType(
            {document.uid: document.distance for document, _ in found[:wanted]}
        ),
    )


def _count(answers: Mapping[str, AuthorizedHit | None]) -> int:
    return sum(1 for hit in answers.values() if hit is not None)
