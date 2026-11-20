"""Vector candidates are checked chunk by chunk (spec 11, R0; MUST 1).

A chunk of an older body is no candidate, and it is dropped before the
chunks of a document are put together: a stale nearest chunk must not
rank its document. The next page is asked after every chunk read, the
dropped ones included.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.backend.records import VectorPage
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.search import collect_vector

CONTRACT = 1
CURRENT = CurrentVersions(versions={"a": 2, "b": 2, "c": 2}, contract=CONTRACT)
PREDICATE = Predicate("/site", Tokens(("Anonymous",)), ANY_TIME)


class Catalog:
    def allow_inactive(self, query: dict[str, Any]) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [SimpleNamespace(UID=uid) for uid in query["UID"]]


def hit(uid: str, version: int, distance: float, index: int = 0) -> VectorHit:
    return VectorHit(
        uid=uid,
        generation="0" * 16,
        chunk_index=index,
        distance=distance,
        source_start=index,
        source_end=index + 1,
        body_version=version,
        body_contract=CONTRACT,
    )


class Scripted:
    """Returns the scripted hits, nearest first, a page at a time."""

    def __init__(self, hits: Sequence[VectorHit]) -> None:
        self.hits = list(hits)
        self.offsets: list[int] = []

    def search_vector(
        self, table: Any, predicate: Any, query: Any, *, limit: int, offset: int = 0
    ) -> VectorPage:
        self.offsets.append(offset)
        page = self.hits[offset : offset + limit]
        return VectorPage(hits=tuple(page), exhausted=offset + limit >= len(self.hits))


def collect(backend: Scripted, wanted: int) -> list[str]:
    found = collect_vector(
        backend,  # type: ignore[arg-type]
        FinalAuthorizer(Catalog()),
        "chunks",  # type: ignore[arg-type]
        PREDICATE,
        query=(1.0, 0.0),
        filters={},
        wanted=wanted,
        current=CURRENT,
    )
    return [h.uid for h in found.hits]


def test_a_stale_nearest_chunk_does_not_rank_its_document() -> None:
    backend = Scripted([hit("a", 1, 0.1), hit("b", 2, 0.2), hit("a", 2, 0.3, index=1)])
    # "a" ranks by its current chunk, behind "b".
    assert collect(backend, 3) == ["b", "a"]


def test_a_document_with_only_stale_chunks_is_no_candidate() -> None:
    backend = Scripted([hit("a", 1, 0.1), hit("b", 2, 0.2)])
    assert collect(backend, 3) == ["b"]


def test_a_chunk_without_a_version_is_no_candidate() -> None:
    stale = VectorHit("a", "0" * 16, 0, 0.1, 0, 1)
    backend = Scripted([stale, hit("b", 2, 0.2)])
    assert collect(backend, 3) == ["b"]


def test_the_next_page_starts_after_every_chunk_read() -> None:
    # Many stale chunks first: the rounds go on past them.
    stale = [hit("a", 1, 0.01 * n, index=n) for n in range(1, 6)]
    backend = Scripted([*stale, hit("c", 2, 0.9)])
    assert collect(backend, 1) == ["c"]
    # Three chunks a round (wanted 1): the second round reads from 3.
    assert backend.offsets == [0, 3]
