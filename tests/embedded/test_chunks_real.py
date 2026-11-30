"""The chunks table on a real LanceDB directory.

What the version probes did not look at: a merge on two key columns that
also removes leftovers, brute-force cosine search with a filter, and a
table replaced under an open handle.
"""

from __future__ import annotations

import math
import random
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import CHUNKS_INDEX_PLAN
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/site"
GEN = "0000000000000001"
NOW = datetime(2026, 4, 11, 12, 0, tzinfo=UTC)
DOCUMENTS = documents_table_name(SITE)
CHUNKS = chunks_table_name(SITE)
EVERYTHING = Predicate(SITE, UNRESTRICTED, ANY_TIME)


def filters(*acl: str) -> FilterColumns:
    return FilterColumns(acl or ("Anonymous",), None, None)


def chunk_set(uid: str, vectors: list[list[float]], *acl: str) -> ChunkSet:
    return ChunkSet(
        uid,
        GEN,
        tuple(
            ChunkRow(uid, GEN, index, index * 10, index * 10 + 5, vector, filters(*acl))
            for index, vector in enumerate(vectors)
        ),
    )


def backend_with(tmp_path: Path, dimension: int, uids: list[str]) -> EmbeddedBackend:
    backend = EmbeddedBackend(tmp_path / "lancedb")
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
                    filters(),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in uids
            ),
            indexed_at=NOW,
        ),
    )
    assert backend.ensure_chunks_table(CHUNKS, dimension) is True
    return backend


def raw_rows(backend: EmbeddedBackend) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = backend._handle(CHUNKS).search().limit(None).to_list()
    return rows


def test_chunks_table_has_its_scalar_indexes_and_no_text_index(tmp_path: Path) -> None:
    backend = backend_with(tmp_path, 3, [])
    indexed = {
        tuple(config.columns): config.index_type
        for config in backend._handle(CHUNKS).list_indices()
    }
    assert set(indexed) == {(spec.column,) for spec in CHUNKS_INDEX_PLAN}
    assert {spec.column: spec.kind for spec in CHUNKS_INDEX_PLAN} == {
        "uid": "BTREE",
        "allowed_roles_and_users": "LABEL_LIST",
    }
    assert not any("FTS" in str(kind).upper() for kind in indexed.values())
    backend.close()


def test_two_column_merge_insert_with_leftover_delete_is_one_version(
    tmp_path: Path,
) -> None:
    backend = backend_with(tmp_path, 3, ["a", "b", "c"])
    backend.replace_chunk_sets(
        CHUNKS,
        DOCUMENTS,
        [
            chunk_set("a", [[1, 0, 0], [0, 1, 0], [0, 0, 1]]),
            chunk_set("b", [[1, 1, 0]]),
            chunk_set("c", [[0, 1, 1]]),
        ],
    )
    before = backend.refresh(CHUNKS)
    # a: chunk 0 changes, chunks 1 and 2 go. c: every chunk goes. b: untouched.
    result = backend.replace_chunk_sets(
        CHUNKS, DOCUMENTS, [chunk_set("a", [[0.5, 0.5, 0]]), chunk_set("c", [])]
    )
    assert result.version == before + 1
    assert backend.refresh(CHUNKS) == before + 1
    rows = {(row["uid"], row["chunk_index"]): row for row in raw_rows(backend)}
    assert set(rows) == {("a", 0), ("b", 0)}
    assert rows["a", 0]["vector"] == [0.5, 0.5, 0.0]
    assert rows["a", 0]["site_id"] == SITE
    assert rows["b", 0]["vector"] == [1.0, 1.0, 0.0]
    backend.close()


def test_bruteforce_cosine_with_prefilter_and_offset(tmp_path: Path) -> None:
    backend = backend_with(tmp_path, 3, ["a", "b", "c", "d"])
    backend.replace_chunk_sets(
        CHUNKS,
        DOCUMENTS,
        [
            chunk_set("a", [[1, 0, 0]], "Manager"),
            chunk_set("b", [[1, 0, 0.1]]),
            chunk_set("c", [[1, 0.2, 0]]),
            chunk_set("d", [[0, 1, 0]]),
        ],
    )
    anonymous = Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME)
    page = backend.search_vector(CHUNKS, anonymous, [1.0, 0.0, 0.0], limit=2)
    # The nearest row is filtered out before the limit is applied.
    assert [hit.uid for hit in page.hits] == ["b", "c"]
    assert not page.exhausted
    assert page.hits[0].distance == pytest.approx(1 - 1 / math.sqrt(1.01), abs=1e-6)
    rest = backend.search_vector(CHUNKS, anonymous, [1.0, 0.0, 0.0], limit=2, offset=2)
    assert [hit.uid for hit in rest.hits] == ["d"]
    assert rest.exhausted
    assert rest.hits[0].distance == pytest.approx(1.0, abs=1e-6)
    backend.close()


def _reference(
    query: list[float], vectors: dict[tuple[str, int], list[float]]
) -> list[tuple[str, int]]:
    numpy = pytest.importorskip("numpy")
    q = numpy.asarray(query, dtype=numpy.float64)
    distances = {}
    for key, vector in vectors.items():
        v = numpy.asarray(vector, dtype=numpy.float32).astype(numpy.float64)
        cosine = float(q @ v / (numpy.linalg.norm(q) * numpy.linalg.norm(v)))
        distances[key] = 1.0 - cosine
    return sorted(distances, key=lambda key: (distances[key], key))


def test_bruteforce_matches_numpy_reference(tmp_path: Path) -> None:
    randomness = random.Random(20261118)
    dimension = 16
    uids = [f"doc{number:02d}" for number in range(40)]
    backend = backend_with(tmp_path, dimension, uids)
    vectors: dict[tuple[str, int], list[float]] = {}
    sets = []
    for uid in uids:
        rows = [
            [randomness.gauss(0, 1) for _ in range(dimension)]
            for _ in range(randomness.randint(1, 6))
        ]
        sets.append(chunk_set(uid, rows))
        vectors.update({(uid, index): row for index, row in enumerate(rows)})
    backend.replace_chunk_sets(CHUNKS, DOCUMENTS, sets)
    for _ in range(5):
        query = [randomness.gauss(0, 1) for _ in range(dimension)]
        page = backend.search_vector(CHUNKS, EVERYTHING, query, limit=len(vectors))
        found = [(hit.uid, hit.chunk_index) for hit in page.hits]
        # Every row is compared (no approximate index): the order is exact.
        assert found == _reference(query, vectors)
        assert page.exhausted
        top = backend.search_vector(CHUNKS, EVERYTHING, query, limit=10, offset=5)
        assert [(hit.uid, hit.chunk_index) for hit in top.hits] == found[5:15]
    backend.close()


def test_reset_table_is_seen_after_refresh(tmp_path: Path) -> None:
    backend = backend_with(tmp_path, 3, ["a"])
    backend.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set("a", [[1, 0, 0]])])
    reader = ReadOnlyBackend(tmp_path / "lancedb")
    assert reader.count_chunks(CHUNKS) == 1

    backend.reset_chunks_table(CHUNKS, 4)
    backend.replace_chunk_sets(
        CHUNKS, DOCUMENTS, [chunk_set("a", [[0, 0, 0, 1], [0, 0, 1, 0]])]
    )
    # The handle that was open keeps working and moves to the new table.
    reader.refresh(CHUNKS)
    assert reader.count_chunks(CHUNKS) == 2
    page = reader.search_vector(CHUNKS, EVERYTHING, [0.0, 0.0, 0.0, 1.0], limit=5)
    assert [(hit.uid, hit.chunk_index) for hit in page.hits] == [("a", 0), ("a", 1)]
    # The scalar indexes are back on the new table.
    assert len(backend._handle(CHUNKS).list_indices()) == len(CHUNKS_INDEX_PLAN)
    reader.close()
    backend.close()


def indexed_columns(backend: EmbeddedBackend) -> dict[str, str]:
    return {
        column: str(config.index_type)
        for config in backend._handle(CHUNKS).list_indices()
        for column in config.columns
    }


def test_reset_chunks_table_recreates_scalar_indexes(tmp_path: Path) -> None:
    backend = backend_with(tmp_path, 3, ["a"])
    before = indexed_columns(backend)
    assert set(before) == {spec.column for spec in CHUNKS_INDEX_PLAN}
    backend.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set("a", [[1, 0, 0]])])
    # Overwriting a table drops its indexes; the reset puts them back, for
    # the same dimension and for another one.
    for dimension in (3, 5):
        backend.reset_chunks_table(CHUNKS, dimension)
        assert indexed_columns(backend) == before
        assert backend.count_chunks(CHUNKS) == 0
    # Also for a table that the reset creates.
    other = chunks_table_name("/other")
    backend.reset_chunks_table(other, 3)
    assert {
        column
        for config in backend._handle(other).list_indices()
        for column in config.columns
    } == set(before)
    backend.close()


def test_search_after_maintenance_unchanged(tmp_path: Path) -> None:
    randomness = random.Random(7)
    uids = [f"doc{number:02d}" for number in range(30)]
    backend = backend_with(tmp_path, 8, uids)
    for start in range(0, 30, 5):
        backend.replace_chunk_sets(
            CHUNKS,
            DOCUMENTS,
            [
                chunk_set(
                    uid,
                    [[randomness.gauss(0, 1) for _ in range(8)] for _ in range(3)],
                    "Anonymous" if number % 2 else "Manager",
                )
                for number, uid in enumerate(uids[start : start + 5], start)
            ],
        )
    backend.delete_chunks(CHUNKS, uids[:3])
    query = [randomness.gauss(0, 1) for _ in range(8)]
    anonymous = Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME)

    def search() -> list[tuple[str, int, float]]:
        page = backend.search_vector(CHUNKS, anonymous, query, limit=200)
        assert page.exhausted
        return [(hit.uid, hit.chunk_index, hit.distance) for hit in page.hits]

    before = search()
    assert len(before) == 3 * 14
    report = backend.maintain(
        CHUNKS, MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
    )
    assert [step.error for step in report.steps] == [None] * 4
    assert backend.unindexed_rows(CHUNKS) == 0
    assert search() == before
    backend.close()


def test_row_without_distance_is_an_error(tmp_path: Path) -> None:
    backend = backend_with(tmp_path, 3, ["a"])
    backend.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set("a", [[1, 0, 0]])])
    real = backend._handle(CHUNKS)

    class NoDistance:
        """A handle whose search results lack the distance column."""

        schema = real.schema

        def search(self, vector: Any) -> Any:
            return self

        def list_indices(self) -> Any:
            # The real indexes: the search goes as far as reading the rows.
            return real.list_indices()

        def __getattr__(self, name: str) -> Any:
            return lambda *args, **kwargs: self

        def to_list(self) -> list[dict[str, Any]]:
            rows = real.search().limit(None).to_list()
            return [
                {key: value for key, value in row.items() if key != "vector"}
                for row in rows
            ]

    backend._handles[CHUNKS] = NoDistance()
    # Not answered as distance 0, which would put the row first.
    with pytest.raises(BackendError, match="returned no distance"):
        backend.search_vector(CHUNKS, EVERYTHING, [1.0, 0.0, 0.0], limit=5)
    backend.close()
