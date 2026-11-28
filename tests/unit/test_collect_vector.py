from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.backend.records import VectorPage
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.authorizer import InvalidFilter
from collective.lancedb.vector import search as search_module
from collective.lancedb.vector.search import CANDIDATE_FACTOR
from collective.lancedb.vector.search import MAX_CHUNK_CANDIDATES
from collective.lancedb.vector.search import MAX_ROUNDS
from collective.lancedb.vector.search import Candidates
from collective.lancedb.vector.search import collect_vector

SITE = "/site"
GEN = "0000000000000001"
DOCUMENTS = documents_table_name(SITE)
CHUNKS = chunks_table_name(SITE)
PREDICATE = Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME)
QUERY = (1.0, 0.0)
PUBLIC = FilterColumns(("Anonymous",), None, None)


class Catalog:
    """Stands in for the restricted catalog: it returns the uids it allows."""

    def __init__(self, allowed: Sequence[str] | None = None) -> None:
        #: None: every uid is allowed.
        self.allowed = None if allowed is None else set(allowed)
        self.queries: list[dict[str, Any]] = []

    def allow_inactive(self, query: dict[str, Any]) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        self.queries.append(query)
        return [
            SimpleNamespace(UID=uid)
            for uid in query["UID"]
            if self.allowed is None or uid in self.allowed
        ]

    def asked(self) -> list[str]:
        return [uid for query in self.queries for uid in query["UID"]]


class Recording(FakeBackend):
    def __init__(self) -> None:
        super().__init__()
        self.searches: list[dict[str, Any]] = []

    def search_vector(
        self,
        table: Any,
        predicate: Predicate,
        query: Sequence[float],
        *,
        limit: int,
        offset: int = 0,
    ) -> VectorPage:
        self.searches.append(
            {
                "table": table,
                "predicate": predicate,
                "query": query,
                "limit": limit,
                "offset": offset,
            }
        )
        return super().search_vector(
            table, predicate, query, limit=limit, offset=offset
        )


def angle(position: int) -> tuple[float, float]:
    """A vector a little further from the query for every position."""
    return (1.0, position / 1000)


def backend_with(documents: dict[str, list[tuple[float, float]]]) -> Recording:
    """uid -> the vectors of its chunks."""
    backend = Recording()
    backend.ensure_table(DOCUMENTS)
    backend.apply(
        DOCUMENTS,
        WriteBatch(
            upserts=tuple(
                DocumentRecord(
                    SITE,
                    uid,
                    GEN,
                    "t",
                    None,
                    "b",
                    PUBLIC,
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in documents
            ),
            indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
        ),
    )
    backend.ensure_chunks_table(CHUNKS, 2)
    backend.replace_chunk_sets(
        CHUNKS,
        DOCUMENTS,
        [
            ChunkSet(
                uid,
                GEN,
                tuple(
                    ChunkRow(
                        uid,
                        GEN,
                        index,
                        index * 10,
                        index * 10 + 5,
                        vector,
                        PUBLIC,
                        body_version=TEST_VERSION,
                        body_contract=BODY_CONTRACT,
                        chunk_total=len(vectors),
                    )
                    for index, vector in enumerate(vectors)
                ),
            )
            for uid, vectors in documents.items()
        ],
    )
    return backend


def collect(
    backend: FakeBackend, catalog: Catalog, wanted: int, **filters: Any
) -> Candidates:
    return collect_vector(
        backend,
        FinalAuthorizer(catalog),
        CHUNKS,
        PREDICATE,
        query=QUERY,
        filters=filters,
        wanted=wanted,
        current=EVERY_UID,
    )


def uids(candidates: Candidates) -> list[str]:
    return [hit.uid for hit in candidates.hits]


def test_constants() -> None:
    assert (CANDIDATE_FACTOR, MAX_CHUNK_CANDIDATES, MAX_ROUNDS) == (3, 600, 3)


def test_nearest_documents_come_first() -> None:
    backend = backend_with(
        {"c": [angle(3)], "a": [angle(1)], "b": [angle(9), angle(2)]}
    )
    catalog = Catalog()
    found = collect(backend, catalog, 2)
    assert uids(found) == ["a", "b"]
    assert found.spans == {"a": (0, 5), "b": (10, 15)}
    assert not found.truncated
    assert [hit.brain.UID for hit in found.hits] == ["a", "b"]
    # One round was enough: three chunks per wanted document.
    assert [(s["limit"], s["offset"]) for s in backend.searches] == [(6, 0)]
    assert backend.searches[0]["table"] == CHUNKS
    assert backend.searches[0]["predicate"] is PREDICATE


def test_filters_reach_the_final_authorization() -> None:
    backend = backend_with({"a": [angle(1)]})
    catalog = Catalog()
    collect(backend, catalog, 1, portal_type="Document")
    assert catalog.queries[0]["portal_type"] == "Document"
    assert catalog.queries[0]["show_inactive"] is True
    with pytest.raises(InvalidFilter):
        collect(backend, catalog, 1, sort_on="created")


def test_refills_after_authorization_drops() -> None:
    # Ten documents, one chunk each; the searcher may see the far half only.
    documents = {f"d{number}": [angle(number)] for number in range(10)}
    backend = backend_with(documents)
    catalog = Catalog(allowed=["d5", "d6", "d7", "d8", "d9"])
    found = collect(backend, catalog, 2)
    assert uids(found) == ["d5", "d6"]
    assert not found.truncated
    # The second round goes on where the first one stopped.
    assert [(s["limit"], s["offset"]) for s in backend.searches] == [(6, 0), (6, 6)]
    # No uid is sent to the catalog twice.
    assert sorted(catalog.asked()) == sorted(f"d{number}" for number in range(10))


class Scripted:
    """A backend that returns the pages it was given, one per call."""

    def __init__(self, *pages: VectorPage) -> None:
        self.pages = list(pages)
        self.offsets: list[int] = []

    def search_vector(self, table: Any, predicate: Any, query: Any, **kw: Any) -> Any:
        self.offsets.append(kw["offset"])
        return self.pages.pop(0)


def chunk(uid: str, index: int, distance: float) -> VectorHit:
    return VectorHit(
        uid,
        GEN,
        index,
        distance,
        index * 10,
        index * 10 + 5,
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def test_representative_chunk_is_reassigned_after_later_round() -> None:
    # A correct table hands out chunks nearest first, so a later round has
    # nothing nearer. A table written to between two rounds can: the
    # documents are put together again from every chunk read so far.
    backend = Scripted(
        VectorPage((chunk("x", 0, 0.4), chunk("hidden", 0, 0.5)), exhausted=False),
        VectorPage((chunk("x", 1, 0.1), chunk("y", 0, 0.3)), exhausted=True),
    )
    found = collect(backend, Catalog(allowed=["x", "y"]), 2)  # type: ignore[arg-type]
    assert uids(found) == ["x", "y"]
    assert found.spans == {"x": (10, 15), "y": (0, 5)}
    assert backend.offsets == [0, 2]

    # And the order follows the new nearest chunks.
    backend = Scripted(
        VectorPage((chunk("x", 0, 0.4), chunk("hidden", 0, 0.5)), exhausted=False),
        VectorPage((chunk("y", 0, 0.3), chunk("y", 1, 0.2)), exhausted=True),
    )
    found = collect(backend, Catalog(allowed=["x", "y"]), 2)  # type: ignore[arg-type]
    assert uids(found) == ["y", "x"]
    assert found.spans == {"y": (10, 15), "x": (0, 5)}


def test_span_is_that_of_the_nearest_chunk() -> None:
    backend = backend_with(
        {
            "blocked": [angle(1), angle(2), angle(3), angle(4)],
            "late": [angle(9), angle(5)],
            "other": [angle(6)],
        }
    )
    found = collect(backend, Catalog(allowed=["late", "other"]), 1)
    assert uids(found) == ["late"]
    assert found.spans == {"late": (10, 15)}
    assert len(backend.searches) == 2


def test_truncated_when_rounds_run_out() -> None:
    # Many chunks of documents the searcher may not see come first.
    documents = {f"hidden{number:02d}": [angle(number)] * 3 for number in range(12)}
    documents["seen"] = [angle(500)]
    backend = backend_with(documents)
    catalog = Catalog(allowed=["seen"])
    found = collect(backend, catalog, 1)
    # Three rounds of three chunks did not reach it, and there was more to read.
    assert uids(found) == []
    assert found.truncated
    assert [(s["limit"], s["offset"]) for s in backend.searches] == [
        (3, 0),
        (3, 3),
        (3, 6),
    ]
    assert len(backend.searches) == MAX_ROUNDS


def test_not_truncated_when_everything_was_read() -> None:
    backend = backend_with({"a": [angle(1)], "b": [angle(2)]})
    found = collect(backend, Catalog(allowed=["b"]), 5)
    assert uids(found) == ["b"]
    # Fewer than wanted, but that is all there is.
    assert not found.truncated
    assert len(backend.searches) == 1
    empty = collect(backend_with({}), Catalog(), 5)
    assert (empty.hits, dict(empty.spans), empty.truncated) == ((), {}, False)


def test_result_is_cut_at_wanted() -> None:
    backend = backend_with({f"d{number}": [angle(number)] for number in range(9)})
    found = collect(backend, Catalog(), 2)
    assert uids(found) == ["d0", "d1"]
    assert set(found.spans) == {"d0", "d1"}
    # Enough was found: not "truncated", whatever else there is.
    assert not found.truncated


def test_chunks_per_round_are_capped() -> None:
    backend = backend_with({"a": [angle(1)]})
    collect(backend, Catalog(), 101)
    assert backend.searches[0]["limit"] == 303
    backend.searches.clear()
    collect(backend, Catalog(), 5000)
    assert backend.searches[0]["limit"] == MAX_CHUNK_CANDIDATES
    for wanted in (0, -1):
        with pytest.raises(ValueError):
            collect(backend, Catalog(), wanted)


def test_query_embedded_once() -> None:
    # The query arrives as a vector and every round searches with that very
    # vector: nothing here embeds.
    documents = {f"d{number}": [angle(number)] for number in range(10)}
    backend = backend_with(documents)
    collect(backend, Catalog(allowed=["d9"]), 1)
    assert len(backend.searches) == 3
    assert all(search["query"] is QUERY for search in backend.searches)
    assert not hasattr(search_module, "embed_query")


def test_no_counts_in_response_or_log(caplog: pytest.LogCaptureFixture) -> None:
    documents = {f"secret{number}": [angle(number)] for number in range(5)}
    documents["public"] = [angle(50)]
    backend = backend_with(documents)
    with caplog.at_level(logging.DEBUG):
        found = collect(backend, Catalog(allowed=["public"]), 1)
    assert uids(found) == ["public"]
    # Neither the uids that were dropped nor how many there were.
    assert caplog.records == []
    assert {field for field in Candidates.__dataclass_fields__} == {
        "hits",
        "spans",
        "truncated",
        "distances",
    }
    assert "secret" not in repr(found)
    assert set(found.spans) == {"public"}
    # Distances of the authorized documents only.
    assert set(found.distances) == {"public"}
