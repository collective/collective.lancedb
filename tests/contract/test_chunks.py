"""The chunks table: the same tests against every backend."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest

from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import ActiveAt
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.backend.schema import DOCUMENTS_SCHEMA
from collective.lancedb.backend.schema import FILTER_COLUMN_NAMES
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import chunks_table_name

DIMENSION = 3
X = (1.0, 0.0, 0.0)
Y = (0.0, 1.0, 0.0)
Z = (0.0, 0.0, 1.0)
XY = (1.0, 1.0, 0.0)
NEAR_X = (1.0, 0.1, 0.0)
PUBLIC = FilterColumns(("Anonymous",), None, None)


@pytest.fixture
def chunks(harness: Any) -> Any:
    table = chunks_table_name(harness.site_id)
    assert harness.backend.ensure_chunks_table(table, DIMENSION) is True
    return table


def chunk_set(
    harness: Any,
    uid: str,
    generation: int,
    vectors: list[tuple[float, ...]],
    *,
    filters: FilterColumns = PUBLIC,
) -> ChunkSet:
    return ChunkSet(
        uid,
        harness.gen(generation),
        tuple(
            ChunkRow(
                uid=uid,
                generation=harness.gen(generation),
                chunk_index=index,
                source_start=index * 100,
                source_end=index * 100 + 50,
                vector=vector,
                filters=filters,
            )
            for index, vector in enumerate(vectors)
        ),
    )


def everything(harness: Any) -> Predicate:
    return Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)


def hits(
    harness: Any, table: Any, query: tuple[float, ...] = X, predicate: Any = None
) -> tuple[VectorHit, ...]:
    page = harness.backend.search_vector(
        table, predicate or everything(harness), query, limit=100
    )
    assert page.exhausted
    found: tuple[VectorHit, ...] = page.hits
    return found


def keys(found: tuple[VectorHit, ...]) -> list[tuple[str, int]]:
    return [(hit.uid, hit.chunk_index) for hit in found]


# -- the table ----------------------------------------------------------------


def test_chunk_filter_columns_match_documents() -> None:
    schema = chunks_schema(384)
    for name in FILTER_COLUMN_NAMES:
        assert schema.field(name).equals(DOCUMENTS_SCHEMA.field(name)), name
    assert schema.field("vector").type.list_size == 384
    assert schema.names[:7] == [
        "site_id",
        "uid",
        "generation",
        "chunk_index",
        "source_start",
        "source_end",
        "vector",
    ]
    # The text stays in the documents table.
    assert not {"title", "description", "body"} & set(schema.names)


def test_chunks_table_name_is_apart_from_the_documents_tables(harness: Any) -> None:
    name = chunks_table_name(harness.site_id)
    assert name.startswith("chunks__")
    assert name != harness.table
    assert name.removeprefix("chunks__") == harness.table.removeprefix("documents__")
    with pytest.raises(ValueError):
        chunks_table_name("")


def test_ensure_chunks_table_creates_once(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    assert backend.table_exists(chunks)
    assert chunks in backend.list_tables()
    assert backend.count_chunks(chunks) == 0
    empty = backend.search_vector(chunks, everything(harness), X, limit=5)
    assert empty.hits == () and empty.exhausted
    backend.replace_chunk_sets(chunks, harness.table, [])
    harness.write(harness.record("u1"))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [X])]
    )
    # Asking again keeps the rows and says the table was there.
    assert backend.ensure_chunks_table(chunks, DIMENSION) is False
    assert backend.count_chunks(chunks) == 1


def test_ensure_chunks_table_refuses_another_dimension(
    harness: Any, chunks: Any
) -> None:
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_chunks_table(chunks, DIMENSION + 1)
    # The documents table is not a chunks table.
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_chunks_table(harness.table, DIMENSION)
    for dimension in (0, -1, True, 3.0):
        with pytest.raises(ValueError):
            harness.backend.ensure_chunks_table(chunks, dimension)


def test_chunk_calls_on_a_documents_table_raise_schema_mismatch(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    documents = harness.table
    harness.write(harness.record("u1"))
    version = backend.refresh(documents)
    calls = [
        lambda: backend.ensure_chunks_table(documents, DIMENSION),
        lambda: backend.reset_chunks_table(documents, DIMENSION),
        lambda: backend.replace_chunk_sets(
            documents, documents, [chunk_set(harness, "u1", 1, [X])]
        ),
        lambda: backend.replace_chunk_sets(documents, documents, []),
        lambda: backend.delete_chunks(documents, ["u1"]),
        lambda: backend.update_chunk_filters(documents, [harness.filters("u1", 2)]),
        lambda: backend.update_chunk_filters(documents, []),
        lambda: backend.chunk_generations(documents, ["u1"]),
        lambda: backend.chunk_generations(documents, []),
        lambda: backend.count_chunks(documents),
        lambda: backend.search_vector(documents, everything(harness), X, limit=1),
    ]
    for call in calls:
        with pytest.raises(SchemaMismatch):
            call()
    # Nothing was written to, or removed from, the documents table.
    assert backend.refresh(documents) == version
    assert backend.count_rows(documents) == 1
    assert set(harness.texts("u1")) == {"u1"}


def test_reset_chunks_table_empties_and_changes_dimension(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [X])]
    )
    reader = harness.reader()
    assert reader.count_chunks(chunks) == 1

    before = backend.refresh(chunks)
    backend.reset_chunks_table(chunks, 4)
    # The same table goes on with a later version: it was not dropped.
    assert backend.refresh(chunks) > before
    assert backend.count_chunks(chunks) == 0
    assert backend.ensure_chunks_table(chunks, 4) is False
    with pytest.raises(SchemaMismatch):
        backend.ensure_chunks_table(chunks, DIMENSION)
    four = ChunkSet(
        "u1",
        harness.gen(1),
        (ChunkRow("u1", harness.gen(1), 0, 0, 5, (0.0, 0.0, 0.0, 1.0), PUBLIC),),
    )
    backend.replace_chunk_sets(chunks, harness.table, [four])
    found = backend.search_vector(
        chunks, everything(harness), (0.0, 0.0, 0.0, 1.0), limit=5
    )
    assert keys(found.hits) == [("u1", 0)]
    # A reader that had the old table open reads the new one after a refresh.
    reader.refresh(chunks)
    assert reader.count_chunks(chunks) == 1
    # A table that does not exist yet is created.
    other = chunks_table_name("/sites/Other")
    backend.reset_chunks_table(other, 2)
    assert backend.count_chunks(other) == 0


def test_chunk_calls_without_table_raise(harness: Any) -> None:
    backend = harness.backend
    missing = chunks_table_name("/sites/None")
    calls = [
        lambda: backend.replace_chunk_sets(missing, harness.table, []),
        lambda: backend.delete_chunks(missing, ["u1"]),
        lambda: backend.update_chunk_filters(missing, [harness.filters("u1")]),
        lambda: backend.chunk_generations(missing, ["u1"]),
        lambda: backend.count_chunks(missing),
    ]
    for call in calls:
        with pytest.raises(TableMissing):
            call()


# -- replace_chunk_sets ---------------------------------------------------------


def test_replace_chunk_sets_replaces_and_removes_leftovers(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u3"))
    first = backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [X, Y, Z]),
            chunk_set(harness, "u2", 1, [XY]),
            chunk_set(harness, "u3", 1, [Z, Z]),
        ],
    )
    assert first.rows_written == 6
    assert first.rows_removed == 0
    assert first.skipped_stale == ()
    assert first.skipped_missing == ()
    assert backend.count_chunks(chunks) == 6

    harness.write(harness.record("u1", 2))
    second = backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 2, [XY])]
    )
    # One commit for the whole call: no moment with the old chunks gone and
    # the new ones not yet there.
    assert second.version == first.version + 1
    assert second.rows_written == 1
    # The two chunks the new set no longer has.
    assert second.rows_removed == 2
    assert backend.count_chunks(chunks) == 4
    found = {(hit.uid, hit.chunk_index): hit for hit in hits(harness, chunks)}
    assert set(found) == {("u1", 0), ("u2", 0), ("u3", 0), ("u3", 1)}
    assert found["u1", 0].generation == harness.gen(2)
    assert found["u1", 0].distance == pytest.approx(found["u2", 0].distance)
    assert (found["u3", 1].source_start, found["u3", 1].source_end) == (100, 150)
    # The chunks of the other documents were not touched.
    assert found["u2", 0].generation == harness.gen(1)


def test_replace_chunk_sets_writes_several_documents_in_one_commit(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u3"))
    before = backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [X, Y])]
    ).version
    result = backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [Z]),
            chunk_set(harness, "u2", 1, [X]),
            chunk_set(harness, "u3", 1, []),
        ],
    )
    assert result.version == before + 1
    assert keys(hits(harness, chunks)) == [("u2", 0), ("u1", 0)]
    # Nothing to do writes nothing.
    assert backend.replace_chunk_sets(chunks, harness.table, []).version == (
        result.version
    )


def test_replace_chunk_sets_skips_stale_generation(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1", 5), harness.record("u2", 5))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 5, [X])]
    )
    harness.write(harness.record("u1", 7))
    # The document was written again after this text was embedded.
    result = backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 6, [Y, Y]), chunk_set(harness, "u2", 5, [Z])],
    )
    assert result.skipped_stale == ("u1",)
    assert result.skipped_missing == ()
    assert result.rows_written == 1
    # The old chunks of u1 stay until the new text is embedded.
    assert backend.chunk_generations(chunks, ["u1", "u2"]) == {
        "u1": harness.gen(5),
        "u2": harness.gen(5),
    }
    assert keys(hits(harness, chunks)) == [("u1", 0), ("u2", 0)]


@pytest.mark.parametrize(
    "restored", [0, 1, 3, 5], ids=["empty", "fewer", "as-many", "more"]
)
def test_older_set_replaces_chunks_that_are_newer_than_the_document(
    harness: Any, chunks: Any, restored: int
) -> None:
    # The documents table was taken back: its row is older than the chunks.
    # The row is what counts, and a set made of it replaces them all,
    # however many chunks it has, and also when it has none.
    backend = harness.backend
    harness.write(harness.record("u1", 3), harness.record("u2", 3))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 3, [X, Y, Z]), chunk_set(harness, "u2", 3, [X])],
    )
    backend.delete_rows(harness.table, ["u1"])
    harness.write(harness.record("u1", 1))
    result = backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [XY] * restored)]
    )
    # The three newer chunks went, all of them; the set was written whole.
    assert (result.rows_written, result.rows_removed) == (restored, 3)
    assert (result.skipped_stale, result.skipped_missing) == ((), ())
    found = {
        (hit.uid, hit.chunk_index): hit.generation for hit in hits(harness, chunks)
    }
    expected = {("u1", index): harness.gen(1) for index in range(restored)}
    assert found == expected | {("u2", 0): harness.gen(3)}
    # Written again, nothing changes: the chunks are those of the row.
    again = backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [XY] * restored)]
    )
    assert (again.rows_written, again.rows_removed) == (restored, 0)


def test_restored_and_current_documents_in_one_write(harness: Any, chunks: Any) -> None:
    # Each document is judged by its own row: one whose chunks are ahead of
    # it, one that is written for the first time, one written again.
    backend = harness.backend
    harness.write(harness.record("u1", 3), harness.record("u3", 2))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 3, [X, Y, Z]), chunk_set(harness, "u3", 2, [X, Y])],
    )
    backend.delete_rows(harness.table, ["u1"])
    harness.write(harness.record("u1", 1), harness.record("u2", 5))
    result = backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [XY]),
            chunk_set(harness, "u2", 5, [Z, Z]),
            chunk_set(harness, "u3", 2, [Z]),
        ],
    )
    assert (result.rows_written, result.rows_removed) == (4, 4)
    found = {
        (hit.uid, hit.chunk_index): hit.generation for hit in hits(harness, chunks)
    }
    assert found == {
        ("u1", 0): harness.gen(1),
        ("u2", 0): harness.gen(5),
        ("u2", 1): harness.gen(5),
        ("u3", 0): harness.gen(2),
    }


@pytest.mark.parametrize("set_generation", [2, 4], ids=["older", "newer"])
def test_set_of_another_generation_than_the_document_is_not_written(
    harness: Any, chunks: Any, set_generation: int
) -> None:
    # A set is made of one row of the documents table. If the row is of
    # another generation by now, older or newer, the set is not of it.
    backend = harness.backend
    harness.write(harness.record("u1", 3))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 3, [X, Y])]
    )
    result = backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", set_generation, [Z, Z, Z])]
    )
    assert result.skipped_stale == ("u1",)
    assert (result.rows_written, result.rows_removed) == (0, 0)
    found = {
        (hit.uid, hit.chunk_index): hit.generation for hit in hits(harness, chunks)
    }
    assert found == {("u1", 0): harness.gen(3), ("u1", 1): harness.gen(3)}


def test_replace_chunk_sets_reports_missing_document(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 1, [X]), chunk_set(harness, "u2", 1, [Y])],
    )
    harness.write(harness.tombstone("u1", 2))
    result = backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 2, [Z]), chunk_set(harness, "never", 1, [Z])],
    )
    assert result.skipped_missing == ("u1", "never")
    assert result.rows_written == 0
    # Chunks of a deleted document are removed, not written; a document
    # that never had any loses none.
    assert result.rows_removed == 1
    assert keys(hits(harness, chunks)) == [("u2", 0)]


def test_empty_chunk_set_deletes(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 1, [X, Y]), chunk_set(harness, "u2", 1, [Y])],
    )
    result = backend.replace_chunk_sets(
        chunks, harness.table, [ChunkSet("u1", harness.gen(1), ())]
    )
    assert result.rows_written == 0
    assert result.rows_removed == 2
    assert result.skipped_missing == ()
    assert keys(hits(harness, chunks)) == [("u2", 0)]
    again = backend.replace_chunk_sets(
        chunks, harness.table, [ChunkSet("u1", harness.gen(1), ())]
    )
    assert (again.rows_written, again.rows_removed) == (0, 0)
    assert backend.chunk_generations(chunks, ["u1"]) == {}


def test_replace_chunk_sets_refuses_bad_input(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"))
    one = chunk_set(harness, "u1", 1, [X])
    with pytest.raises(ValueError):
        backend.replace_chunk_sets(chunks, harness.table, [one, one])
    with pytest.raises(ValueError):
        backend.replace_chunk_sets(
            chunks, harness.table, [chunk_set(harness, "u1", 1, [(1.0, 0.0)])]
        )
    with pytest.raises(TableMissing):
        backend.replace_chunk_sets(chunks, chunks_table_name("/sites/None"), [one])
    assert backend.count_chunks(chunks) == 0


def test_chunk_records_check_themselves(harness: Any) -> None:
    gen = harness.gen(1)
    row = ChunkRow("u1", gen, 0, 0, 5, X, PUBLIC)
    with pytest.raises(ValueError):
        ChunkSet("u1", gen, (row, row))
    with pytest.raises(ValueError):
        ChunkSet("u2", gen, (row,))
    with pytest.raises(ValueError):
        ChunkSet("u1", harness.gen(2), (row,))
    for bad in (
        lambda: ChunkRow("", gen, 0, 0, 5, X, PUBLIC),
        lambda: ChunkRow("u1", "1", 0, 0, 5, X, PUBLIC),
        lambda: ChunkRow("u1", gen, -1, 0, 5, X, PUBLIC),
        lambda: ChunkRow("u1", gen, 0, 5, 4, X, PUBLIC),
        lambda: ChunkRow("u1", gen, 0, -1, 4, X, PUBLIC),
        lambda: ChunkRow("u1", gen, 0, 0, 5, (), PUBLIC),
    ):
        with pytest.raises(ValueError):
            bad()


# -- delete_chunks, chunk_generations ------------------------------------------


def test_delete_chunks_removes_every_chunk_of_the_uids(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u3"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [X, Y]),
            chunk_set(harness, "u2", 1, [Y]),
            chunk_set(harness, "u3", 1, [Z]),
        ],
    )
    assert backend.delete_chunks(chunks, ["u1", "u3", "none"]) == 3
    assert backend.delete_chunks(chunks, ["u1"]) == 0
    assert backend.delete_chunks(chunks, []) == 0
    assert keys(hits(harness, chunks)) == [("u2", 0)]
    # The documents table is not touched.
    assert backend.count_rows(harness.table) == 3


def test_chunk_generations_by_uid(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1", 3), harness.record("u2", 4))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 3, [X, Y]), chunk_set(harness, "u2", 4, [Z])],
    )
    assert backend.chunk_generations(chunks, ["u1", "u2", "u3"]) == {
        "u1": harness.gen(3),
        "u2": harness.gen(4),
    }
    assert backend.chunk_generations(chunks, ["u2"]) == {"u2": harness.gen(4)}
    assert backend.chunk_generations(chunks, []) == {}
    assert harness.reader().chunk_generations(chunks, ["u1"]) == {"u1": harness.gen(3)}


def test_chunk_uids_between_reads_a_range_of_uids(harness: Any, chunks: Any) -> None:
    backend = harness.backend

    def between(
        after: str | None,
        through: str | None,
        without: tuple[str, ...] = (),
        limit: int = 100,
    ) -> list[str]:
        return backend.chunk_uids_between(
            chunks, after_uid=after, through_uid=through, without=without, limit=limit
        )

    assert between(None, None) == []
    harness.write(*(harness.record(uid, 2) for uid in ("u1", "u2", "u3", "u4")))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, uid, 2, [X, Y]) for uid in ("u1", "u2", "u3", "u4")],
    )
    # Chunks whose document is gone are found too: nothing else reads them.
    backend.delete_rows(harness.table, ["u3"])
    assert between(None, None) == ["u1", "u2", "u3", "u4"]
    # After is exclusive, through is inclusive.
    assert between("u1", "u3") == ["u2", "u3"]
    assert between("u2", None) == ["u3", "u4"]
    assert between(None, "u1") == ["u1"]
    assert between("u4", None) == []
    assert between("", None) == between(None, None)
    assert between("u0", "u0z") == []
    # The uids of the documents that are known to be there are left out.
    assert between(None, None, ("u1", "u2", "u4")) == ["u3"]
    assert between("u1", "u3", ("u2",)) == ["u3"]
    assert between(None, None, ("u1", "u2", "u3", "u4", "other")) == []


def test_chunk_uids_between_reads_a_bounded_number_of_rows(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    uids = [f"u{number}" for number in range(6)]
    harness.write(*(harness.record(uid) for uid in uids))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, uid, 1, [X, Y]) for uid in uids]
    )

    def some(limit: int, without: tuple[str, ...] = ()) -> list[str]:
        return backend.chunk_uids_between(
            chunks, after_uid=None, through_uid=None, without=without, limit=limit
        )

    # Rows are counted, not uids: two rows are one or two of the documents.
    assert 1 <= len(some(2)) <= 2
    assert set(some(2)) <= set(uids)
    assert 3 <= len(some(5)) <= 5
    assert some(12) == uids
    # What is left out does not use up the bound.
    assert some(4, tuple(uids[:4])) == uids[4:]


def test_chunk_uids_between_needs_a_chunks_table(harness: Any) -> None:
    with pytest.raises(SchemaMismatch):
        harness.backend.chunk_uids_between(
            harness.table, after_uid=None, through_uid=None, without=(), limit=10
        )


def add_raw_chunk(harness: Any, table: Any, row: dict[str, Any]) -> None:
    """Add a chunks row without the contract, as another process could."""
    backend = harness.backend
    if hasattr(backend, "uri"):
        import lancedb
        import pyarrow as pa

        other = lancedb.connect(str(backend.uri)).open_table(table)
        other.add(pa.Table.from_pylist([row], schema=chunks_schema(DIMENSION)))
        backend.refresh(table)
    else:
        backend._add_raw_row(table, row)


def test_chunk_generations_returns_the_smaller_when_uneven(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1", 4), harness.record("u2", 4))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 4, [X, Y]), chunk_set(harness, "u2", 4, [Z])],
    )
    # One chunk of u1 was left behind at an older generation, one is ahead.
    for index, generation in ((2, 3), (3, 5)):
        add_raw_chunk(
            harness,
            chunks,
            {
                "site_id": harness.site_id,
                "uid": "u1",
                "generation": harness.gen(generation),
                "chunk_index": index,
                "source_start": 0,
                "source_end": 1,
                "vector": [0.0, 0.0, 1.0],
                "allowed_roles_and_users": ["Anonymous"],
                "effective": None,
                "expires": None,
            },
        )
    assert backend.count_chunks(chunks) == 5
    # The oldest: the caller reads it as "not caught up yet".
    assert backend.chunk_generations(chunks, ["u1", "u2"]) == {
        "u1": harness.gen(3),
        "u2": harness.gen(4),
    }


# -- update_chunk_filters -------------------------------------------------------


def test_update_chunk_filters_writes_generation_and_skips_newer_rows(
    harness: Any, chunks: Any
) -> None:
    backend = harness.backend
    harness.write(harness.record("u1", 3), harness.record("u2", 9))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [chunk_set(harness, "u1", 3, [X, Y]), chunk_set(harness, "u2", 9, [Z])],
    )
    before = backend.refresh(chunks)
    written = backend.update_chunk_filters(
        chunks,
        [
            harness.filters("u1", 4, acl=("Editor",)),
            # Older than the chunks of u2: not written.
            harness.filters("u2", 8, acl=("Editor",)),
            harness.filters("no-chunks", 4, acl=("Editor",)),
        ],
    )
    assert written == 2
    # Several documents, one commit.
    assert backend.refresh(chunks) == before + 1
    assert backend.chunk_generations(chunks, ["u1", "u2"]) == {
        "u1": harness.gen(4),
        "u2": harness.gen(9),
    }
    editor = Predicate(harness.site_id, Tokens(("Editor",)), ANY_TIME)
    anonymous = Predicate(harness.site_id, Tokens(("Anonymous",)), ANY_TIME)
    assert keys(hits(harness, chunks, X, editor)) == [("u1", 0), ("u1", 1)]
    assert keys(hits(harness, chunks, X, anonymous)) == [("u2", 0)]
    # The same generation is written again (a repeated update).
    assert backend.update_chunk_filters(chunks, [harness.filters("u1", 4)]) == 2
    assert backend.update_chunk_filters(chunks, []) == 0
    assert backend.refresh(chunks) == before + 2


def test_update_chunk_filters_is_one_commit(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    uids = [f"u{number}" for number in range(6)]
    harness.write(*(harness.record(uid) for uid in uids))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, uid, 1, [X, Y]) for uid in uids]
    )
    before = backend.refresh(chunks)
    written = backend.update_chunk_filters(
        chunks, [harness.filters(uid, 2, acl=("Editor",)) for uid in uids]
    )
    assert written == 12
    # Six documents, one new version of the table.
    assert backend.refresh(chunks) == before + 1
    assert set(backend.chunk_generations(chunks, uids).values()) == {harness.gen(2)}
    # An update that changes no row writes no version.
    assert backend.update_chunk_filters(chunks, [harness.filters("u0", 1)]) == 0
    assert backend.update_chunk_filters(chunks, [harness.filters("none", 9)]) == 0
    assert backend.refresh(chunks) == before + 1


def test_update_chunk_filters_writes_the_dates(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [X])]
    )
    later = datetime(2030, 1, 1, tzinfo=UTC)
    backend.update_chunk_filters(chunks, [harness.filters("u1", 2, effective=later)])
    now = Predicate(harness.site_id, UNRESTRICTED, ActiveAt(harness.now))
    then = Predicate(harness.site_id, UNRESTRICTED, ActiveAt(later))
    assert keys(hits(harness, chunks, X, now)) == []
    assert keys(hits(harness, chunks, X, then)) == [("u1", 0)]
    backend.update_chunk_filters(chunks, [harness.filters("u1", 3)])
    assert keys(hits(harness, chunks, X, now)) == [("u1", 0)]


def test_update_chunk_filters_keeps_vectors(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"), harness.record("u2"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [X, NEAR_X, Z]),
            chunk_set(harness, "u2", 1, [XY]),
        ],
    )
    before = hits(harness, chunks, NEAR_X)
    backend.update_chunk_filters(chunks, [harness.filters("u1", 2, acl=("Editor",))])
    after = hits(harness, chunks, NEAR_X)
    assert keys(after) == keys(before)
    assert [hit.distance for hit in after] == [hit.distance for hit in before]
    assert [(hit.source_start, hit.source_end) for hit in after] == [
        (hit.source_start, hit.source_end) for hit in before
    ]
    assert backend.count_chunks(chunks) == 4


def test_update_chunk_filters_refuses_a_uid_twice(harness: Any, chunks: Any) -> None:
    with pytest.raises(ValueError):
        harness.backend.update_chunk_filters(
            chunks, [harness.filters("u1", 1), harness.filters("u1", 2)]
        )


# -- search_vector ---------------------------------------------------------------


def test_search_vector_applies_acl_filter(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("open"), harness.record("closed"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "open", 1, [NEAR_X]),
            # The nearest chunk belongs to a document the searcher may not see.
            chunk_set(
                harness,
                "closed",
                1,
                [X],
                filters=FilterColumns(("Manager",), None, None),
            ),
        ],
    )
    anonymous = Predicate(harness.site_id, Tokens(("Anonymous",)), ANY_TIME)
    manager = Predicate(harness.site_id, Tokens(("Manager", "Anonymous")), ANY_TIME)
    assert keys(hits(harness, chunks, X, anonymous)) == [("open", 0)]
    assert keys(hits(harness, chunks, X, manager)) == [("closed", 0), ("open", 0)]
    # The filter comes before the limit: the one allowed chunk is found even
    # when only one result is asked for.
    page = backend.search_vector(chunks, anonymous, X, limit=1)
    assert keys(page.hits) == [("open", 0)]
    assert page.exhausted


def test_search_vector_applies_site_dates_and_uids(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    later = datetime(2030, 1, 1, tzinfo=UTC)
    harness.write(harness.record("u1"), harness.record("u2"))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [X]),
            chunk_set(
                harness,
                "u2",
                1,
                [X],
                filters=FilterColumns(("Anonymous",), later, None),
            ),
        ],
    )
    active = Predicate(harness.site_id, UNRESTRICTED, ActiveAt(harness.now))
    assert keys(hits(harness, chunks, X, active)) == [("u1", 0)]
    other_site = Predicate("/sites/Other", UNRESTRICTED, ANY_TIME)
    assert keys(hits(harness, chunks, X, other_site)) == []
    only = Predicate(harness.site_id, UNRESTRICTED, ANY_TIME, uids=("u2",))
    assert keys(hits(harness, chunks, X, only)) == [("u2", 0)]
    none = Predicate(harness.site_id, UNRESTRICTED, ANY_TIME, uids=())
    assert keys(hits(harness, chunks, X, none)) == []


def test_search_vector_orders_by_distance_uid_index(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(*(harness.record(uid) for uid in ("a", "b", "c", "d")))
    backend.replace_chunk_sets(
        chunks,
        harness.table,
        [
            # b and c hold the same vector twice: the uid, then the index, decide.
            chunk_set(harness, "c", 1, [XY, XY]),
            chunk_set(harness, "b", 1, [Z, XY]),
            chunk_set(harness, "a", 1, [Y]),
            chunk_set(harness, "d", 1, [X, NEAR_X]),
        ],
    )
    found = hits(harness, chunks, X)
    assert keys(found) == [
        ("d", 0),
        ("d", 1),
        ("b", 1),
        ("c", 0),
        ("c", 1),
        ("a", 0),
        ("b", 0),
    ]
    distances = [hit.distance for hit in found]
    assert distances == sorted(distances)
    # Cosine distance: 0 for the same direction, 1 for a right angle.
    assert distances[0] == pytest.approx(0.0, abs=1e-6)
    assert distances[2] == pytest.approx(1 - 0.5**0.5, abs=1e-6)
    assert distances[-1] == pytest.approx(1.0, abs=1e-6)
    # The length of the query does not matter.
    assert keys(hits(harness, chunks, (5.0, 0.0, 0.0))) == keys(found)


def test_search_vector_pages_with_limit_and_offset(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"))
    vectors = [(1.0, index / 10, 0.0) for index in range(7)]
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, vectors)]
    )
    predicate = everything(harness)
    whole = backend.search_vector(chunks, predicate, X, limit=7)
    assert [hit.chunk_index for hit in whole.hits] == list(range(7))
    assert whole.exhausted
    first = backend.search_vector(chunks, predicate, X, limit=3)
    second = backend.search_vector(chunks, predicate, X, limit=3, offset=3)
    third = backend.search_vector(chunks, predicate, X, limit=3, offset=6)
    assert [hit.chunk_index for hit in first.hits] == [0, 1, 2]
    assert [hit.chunk_index for hit in second.hits] == [3, 4, 5]
    assert [hit.chunk_index for hit in third.hits] == [6]
    assert (first.exhausted, second.exhausted, third.exhausted) == (False, False, True)
    assert not backend.search_vector(chunks, predicate, X, limit=6).exhausted
    beyond = backend.search_vector(chunks, predicate, X, limit=3, offset=20)
    assert beyond.hits == () and beyond.exhausted


def test_search_vector_refuses_bad_arguments(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    predicate = everything(harness)
    for query in ((1.0, 0.0), (1.0, 0.0, 0.0, 0.0), ()):
        with pytest.raises(ValueError):
            backend.search_vector(chunks, predicate, query, limit=5)
    for limit, offset in ((0, 0), (-1, 0), (5, -1)):
        with pytest.raises(ValueError):
            backend.search_vector(chunks, predicate, X, limit=limit, offset=offset)


def test_search_vector_without_table_raises(harness: Any) -> None:
    # No table is not "no results".
    with pytest.raises(TableMissing):
        harness.backend.search_vector(
            chunks_table_name("/sites/None"), everything(harness), X, limit=5
        )
    with pytest.raises(TableMissing):
        harness.reader().search_vector(
            chunks_table_name(harness.site_id), everything(harness), X, limit=5
        )


# -- readers ---------------------------------------------------------------------


def test_read_only_backend_refuses_chunk_writes(harness: Any, chunks: Any) -> None:
    backend = harness.backend
    harness.write(harness.record("u1"))
    backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "u1", 1, [X])]
    )
    version = backend.refresh(chunks)
    reader = harness.reader()
    writes = [
        lambda: reader.ensure_chunks_table(chunks, DIMENSION),
        lambda: reader.ensure_chunks_table(chunks_table_name("/sites/New"), DIMENSION),
        lambda: reader.reset_chunks_table(chunks, DIMENSION),
        lambda: reader.replace_chunk_sets(
            chunks, harness.table, [chunk_set(harness, "u1", 1, [Y])]
        ),
        lambda: reader.delete_chunks(chunks, ["u1"]),
        lambda: reader.update_chunk_filters(chunks, [harness.filters("u1", 2)]),
    ]
    for write in writes:
        with pytest.raises(ReadOnlyError):
            write()
    assert backend.refresh(chunks) == version
    assert not backend.table_exists(chunks_table_name("/sites/New"))
    # The reads work, and see what the writer wrote.
    assert reader.count_chunks(chunks) == 1
    assert reader.chunk_generations(chunks, ["u1"]) == {"u1": harness.gen(1)}
    found = reader.search_vector(chunks, everything(harness), X, limit=5)
    assert keys(found.hits) == [("u1", 0)]
