"""The key column of the chunks table, against every backend: the shapes,
adding the column in place, and a key always written with its vector."""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pytest

from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import CHUNK_KEY_FIELD
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import chunks_schema_without_key
from collective.lancedb.backend.schema import chunks_table_name

DIMENSION = 3
X = (1.0, 0.0, 0.0)
Y = (0.0, 1.0, 0.0)
Z = (0.0, 0.0, 1.0)
PUBLIC = FilterColumns(("Anonymous",), None, None)
KEY = CHUNK_KEY_FIELD.name


def make_table(harness: Any, schema: pa.Schema) -> Any:
    """A chunks table of ``schema``, as an older version or another tool
    made it."""
    table = chunks_table_name(harness.site_id)
    backend = harness.backend
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).create_table(table, schema=schema)
    else:
        from collective.lancedb.backend.fake import _Table

        backend._tables[table] = _Table(schema=schema)
    return table


def chunk_set(
    harness: Any,
    uid: str,
    generation: int,
    vectors: list[tuple[float, ...]],
    keys: list[str | None] | None = None,
    *,
    filters: FilterColumns = PUBLIC,
) -> ChunkSet:
    keys = keys if keys is not None else [None] * len(vectors)
    return ChunkSet(
        uid,
        harness.gen(generation),
        tuple(
            ChunkRow(
                uid=uid,
                generation=harness.gen(generation),
                chunk_index=index,
                source_start=index * 10,
                source_end=index * 10 + 5,
                vector=vector,
                filters=filters,
                embedding_key=key,
            )
            for index, (vector, key) in enumerate(zip(vectors, keys, strict=True))
        ),
    )


def stored(harness: Any, table: Any, uid: str) -> list[tuple[int, Any, list[float]]]:
    """(chunk index, key, vector) of the rows of ``uid``, read as they are."""
    backend = harness.backend
    if hasattr(backend, "uri"):
        import lancedb

        found = (
            lancedb.connect(str(backend.uri))
            .open_table(table)
            .search()
            .where(f"uid = '{uid}'")
            .limit(None)
            .to_list()
        )
    else:
        found = [row for row in backend._tables[table].rows if row["uid"] == uid]
    return sorted(
        (int(row["chunk_index"]), row.get(KEY), [float(v) for v in row["vector"]])
        for row in found
    )


def everything(harness: Any) -> Predicate:
    return Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)


def answers(backend: Any, harness: Any, table: Any) -> list[tuple[str, int]]:
    page = backend.search_vector(table, everything(harness), X, limit=100)
    return [(hit.uid, hit.chunk_index) for hit in page.hits]


# -- the shapes --------------------------------------------------------------------


def test_the_key_follows_the_columns_of_the_older_shape() -> None:
    schema = chunks_schema(DIMENSION)
    # The dates come after it (``test_date_columns``).
    assert schema.names[-3] == KEY
    assert schema.field(KEY).type == pa.string()
    assert schema.field(KEY).nullable
    # The older shape is the same without it and the dates, in the same order.
    assert chunks_schema_without_key(DIMENSION).names == schema.names[:-3]


def test_a_new_table_has_the_key_column(harness: Any) -> None:
    table = chunks_table_name(harness.site_id)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "missing"
    harness.backend.ensure_chunks_table(table, DIMENSION)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "current"


def test_a_table_of_the_older_shape_is_taken_by_ensure(harness: Any) -> None:
    table = make_table(harness, chunks_schema_without_key(DIMENSION))
    assert harness.backend.ensure_chunks_table(table, DIMENSION) is False
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "older"


@pytest.mark.parametrize(
    "schema",
    [
        # The key column of another type.
        chunks_schema_without_key(DIMENSION).append(pa.field(KEY, pa.int64())),
        # Another dimension.
        chunks_schema(DIMENSION + 1),
        chunks_schema_without_key(DIMENSION + 1),
        # Another column at the end.
        chunks_schema(DIMENSION).append(pa.field("other", pa.string())),
    ],
)
def test_other_shapes_are_still_refused(harness: Any, schema: pa.Schema) -> None:
    table = make_table(harness, schema)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "other"
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_chunks_table(table, DIMENSION)
    # Not given the column either.
    assert harness.backend.add_chunk_columns(table, DIMENSION) == "other"


# -- adding the column ---------------------------------------------------------------


def test_the_column_is_added_in_place(harness: Any) -> None:
    table = make_table(harness, chunks_schema_without_key(DIMENSION))
    harness.write(harness.record("u1"), harness.record("u2"))
    harness.backend.replace_chunk_sets(
        table,
        harness.table,
        [chunk_set(harness, "u1", 1, [X, Y]), chunk_set(harness, "u2", 1, [Z])],
    )
    before = answers(harness.backend, harness, table)
    reader = harness.reader()
    assert answers(reader, harness, table) == before
    assert harness.backend.add_chunk_columns(table, DIMENSION) == "current"
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "current"
    # The rows stay, without a key; searches answer the same, also for a
    # reader that had the table open before and after its refresh.
    assert [key for _, key, _ in stored(harness, table, "u1")] == [None, None]
    assert answers(harness.backend, harness, table) == before
    assert answers(reader, harness, table) == before
    reader.refresh(table)
    assert answers(reader, harness, table) == before
    # Once there, adding it again changes nothing.
    assert harness.backend.add_chunk_columns(table, DIMENSION) == "current"
    assert harness.backend.ensure_chunks_table(table, DIMENSION) is False


def test_a_reader_does_not_add_the_column(harness: Any) -> None:
    table = make_table(harness, chunks_schema_without_key(DIMENSION))
    with pytest.raises(ReadOnlyError):
        harness.reader().add_chunk_columns(table, DIMENSION)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "older"


def test_keys_are_dropped_by_a_table_without_the_column(harness: Any) -> None:
    table = make_table(harness, chunks_schema_without_key(DIMENSION))
    harness.write(harness.record("u1"))
    result = harness.backend.replace_chunk_sets(
        table, harness.table, [chunk_set(harness, "u1", 1, [X, Y], ["k0", "k1"])]
    )
    assert result.rows_written == 2
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "older"
    assert [key for _, key, _ in stored(harness, table, "u1")] == [None, None]
    assert harness.backend.chunk_vectors(table, ["u1"], limit=10) == {}


# -- a key always goes with its vector -------------------------------------------------


@pytest.fixture
def keyed(harness: Any) -> Any:
    table = chunks_table_name(harness.site_id)
    harness.backend.ensure_chunks_table(table, DIMENSION)
    return table


def test_keys_are_written_and_read_by_uid(harness: Any, keyed: Any) -> None:
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u3"))
    harness.backend.replace_chunk_sets(
        keyed,
        harness.table,
        [
            chunk_set(harness, "u1", 1, [X, Y], ["a", "b"]),
            chunk_set(harness, "u2", 1, [Z], ["c"]),
            chunk_set(harness, "u3", 1, [X], [None]),
        ],
    )
    found = harness.backend.chunk_vectors(keyed, ["u1", "u3"], limit=10)
    assert set(found) == {"u1"}
    assert set(found["u1"]) == {"a", "b"}
    assert found["u1"]["a"] == pytest.approx(list(X))
    assert found["u1"]["b"] == pytest.approx(list(Y))
    assert harness.backend.chunk_vectors(keyed, [], limit=10) == {}
    assert (
        sum(
            len(by_key)
            for by_key in harness.backend.chunk_vectors(
                keyed, ["u1", "u2"], limit=2
            ).values()
        )
        == 2
    )


def test_a_write_without_keys_empties_the_keys_it_replaces(
    harness: Any, keyed: Any
) -> None:
    # Rows written by a version that does not know the key: their key is
    # empty, never the key of the vector that was there before.
    harness.write(harness.record("u1", 1))
    harness.backend.replace_chunk_sets(
        keyed, harness.table, [chunk_set(harness, "u1", 1, [X, Y], ["a", "b"])]
    )
    harness.write(harness.record("u1", 2))
    harness.backend.replace_chunk_sets(
        keyed, harness.table, [chunk_set(harness, "u1", 2, [Z, X])]
    )
    rows = stored(harness, keyed, "u1")
    assert [key for _, key, _ in rows] == [None, None]
    assert [vector for _, _, vector in rows] == [list(Z), list(X)]
    assert harness.backend.chunk_vectors(keyed, ["u1"], limit=10) == {}


def test_a_filter_update_keeps_keys_and_vectors(harness: Any, keyed: Any) -> None:
    harness.write(harness.record("u1", 1))
    harness.backend.replace_chunk_sets(
        keyed, harness.table, [chunk_set(harness, "u1", 1, [X, Y], ["a", "b"])]
    )
    harness.write(harness.filters("u1", 2, acl=("Member",)))
    assert harness.backend.update_chunk_filters(
        keyed, [harness.filters("u1", 2, acl=("Member",))]
    )
    rows = stored(harness, keyed, "u1")
    assert [(key, vector) for _, key, vector in rows] == [
        ("a", list(X)),
        ("b", list(Y)),
    ]


def test_the_column_is_not_added_once_the_writer_may_not_go_on(harness: Any) -> None:
    from collective.lancedb.backend.errors import WriteStopped

    table = make_table(harness, chunks_schema_without_key(DIMENSION))
    with pytest.raises(WriteStopped):
        harness.backend.add_chunk_columns(table, DIMENSION, may_continue=lambda: False)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "older"
    assert (
        harness.backend.add_chunk_columns(table, DIMENSION, may_continue=lambda: True)
        == "current"
    )
