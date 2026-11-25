"""The created and modified columns of both tables, against every backend:
their place, the older shapes taken and brought up to date in place, the
rows that carry them, and ranges on a chunks table without them."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import Any

import pyarrow as pa
import pytest

from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import WriteStopped
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import TIMESTAMP
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import chunks_schema_before_dates
from collective.lancedb.backend.schema import chunks_schema_without_key
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.backend.schema import table_schema_before_dates

DIMENSION = 3
X = (1.0, 0.0, 0.0)
Y = (0.0, 1.0, 0.0)
PUBLIC = FilterColumns(("Anonymous",), None, None)
CREATED = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
MODIFIED = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)
DATES = ("created", "modified")


def make(harness: Any, table: Any, schema: pa.Schema) -> Any:
    """A table of ``schema``, as an earlier version or another tool made it."""
    backend = harness.backend
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).create_table(table, schema=schema)
    else:
        from collective.lancedb.backend.fake import _Table

        backend._tables[table] = _Table(schema=schema)
    return table


def older_documents(harness: Any) -> Any:
    """The site's documents table in the shape before the dates."""
    table = documents_table_name("/older")
    return make(harness, table, table_schema_before_dates())


def dated(harness: Any, uid: str, generation: int = 1, **kw: Any) -> Any:
    record = harness.record(uid, generation, **kw)
    return replace(record, created=CREATED, modified=MODIFIED)


# -- the place of the columns ----------------------------------------------------------


def test_the_dates_are_the_last_columns_of_both_tables() -> None:
    documents = table_schema()
    assert documents.names[-2:] == list(DATES)
    assert table_schema_before_dates().names == documents.names[:-2]
    chunks = chunks_schema(DIMENSION)
    assert chunks.names[-4:] == ["chunk_total", "embedding_key", *DATES]
    assert chunks_schema_before_dates(DIMENSION).names == chunks.names[:-2]
    assert chunks_schema_without_key(DIMENSION).names == chunks.names[:-3]
    for schema in (documents, chunks):
        for name in DATES:
            assert schema.field(name).type == TIMESTAMP
            assert schema.field(name).nullable


# -- the documents table ---------------------------------------------------------------


def test_a_new_documents_table_has_the_dates(harness: Any) -> None:
    assert harness.backend.document_table_shape(harness.table) == "current"


def test_the_older_documents_table_is_taken_and_brought_up_to_date(
    harness: Any,
) -> None:
    table = older_documents(harness)
    assert harness.backend.document_table_shape(table) == "older"
    harness.backend.ensure_table(table)
    assert harness.backend.document_table_shape(table) == "older"
    assert harness.backend.add_document_columns(table) == "current"
    assert harness.backend.document_table_shape(table) == "current"
    # Once there, adding them again changes nothing.
    assert harness.backend.add_document_columns(table) == "current"


@pytest.mark.parametrize(
    "schema",
    [
        # One of the two dates only: a shape no version makes.
        table_schema_before_dates().append(pa.field("created", TIMESTAMP)),
        table_schema_before_dates()
        .append(pa.field("created", pa.string()))
        .append(pa.field("modified", TIMESTAMP)),
        pa.schema([("other", pa.int64())]),
    ],
)
def test_other_documents_shapes_are_refused(harness: Any, schema: pa.Schema) -> None:
    table = make(harness, documents_table_name("/other"), schema)
    assert harness.backend.document_table_shape(table) == "other"
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_table(table)
    assert harness.backend.add_document_columns(table) == "other"


def test_the_dates_are_not_added_once_the_writer_may_not_go_on(harness: Any) -> None:
    table = older_documents(harness)
    with pytest.raises(WriteStopped):
        harness.backend.add_document_columns(table, may_continue=lambda: False)
    assert harness.backend.document_table_shape(table) == "older"
    assert harness.backend.add_document_columns(table, may_continue=lambda: True) == (
        "current"
    )


def test_a_reader_does_not_add_the_dates(harness: Any) -> None:
    table = older_documents(harness)
    with pytest.raises(ReadOnlyError):
        harness.reader().add_document_columns(table)


def test_the_dates_of_a_record_are_read_back(harness: Any) -> None:
    harness.write(dated(harness, "u1"), harness.record("u2"))
    found = {
        record.uid: record
        for record in harness.backend.read_records(
            harness.table, harness.site_id, limit=10
        )
    }
    assert (found["u1"].created, found["u1"].modified) == (CREATED, MODIFIED)
    assert (found["u2"].created, found["u2"].modified) == (None, None)
    (one,) = harness.backend.read_records(
        harness.table, harness.site_id, uids=["u1"], limit=1
    )
    assert (one.created, one.modified) == (CREATED, MODIFIED)


def test_an_older_table_is_read_without_its_missing_dates(harness: Any) -> None:
    table = older_documents(harness)
    # A row as the earlier version wrote it (this version does not write
    # to a table before it has the dates).
    old_row(harness, table, harness.record("u1", site_id="/older"))
    for found in (
        harness.backend.read_records(table, "/older", limit=10),
        harness.backend.read_records(table, "/older", uids=["u1"], limit=1),
        harness.backend.read_records(table, "/older", limit=10, with_body=False),
    ):
        (record,) = found
        assert (record.created, record.modified) == (None, None)
        assert record.filters.allowed_roles_and_users == ("Anonymous",)
    # The columns added, the row is read as it was.
    harness.backend.add_document_columns(table)
    (record,) = harness.backend.read_records(table, "/older", limit=10)
    assert record.body == "Body text"


def old_row(harness: Any, table: Any, record: Any) -> None:
    from collective.lancedb.backend.rows import document_row

    row = document_row(record, harness.now)
    for name in DATES:
        del row[name]
    backend = harness.backend
    if hasattr(backend, "uri"):
        import lancedb

        other = lancedb.connect(str(backend.uri)).open_table(table)
        other.add(pa.Table.from_pylist([row], schema=other.schema))
        backend.refresh(table)
    else:
        backend._add_raw_row(table, row)


# -- the chunks table ----------------------------------------------------------------


@pytest.mark.parametrize(
    "older", [chunks_schema_without_key, chunks_schema_before_dates]
)
def test_both_older_chunks_tables_get_the_missing_columns(
    harness: Any, older: Any
) -> None:
    table = make(harness, chunks_table_name(harness.site_id), older(DIMENSION))
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "older"
    assert harness.backend.ensure_chunks_table(table, DIMENSION) is False
    assert harness.backend.add_chunk_columns(table, DIMENSION) == "current"
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "current"


def test_a_chunks_table_with_one_date_only_is_refused(harness: Any) -> None:
    schema = chunks_schema_before_dates(DIMENSION).append(
        pa.field("created", TIMESTAMP)
    )
    table = make(harness, chunks_table_name(harness.site_id), schema)
    assert harness.backend.chunk_table_shape(table, DIMENSION) == "other"
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_chunks_table(table, DIMENSION)


def chunk_set(harness: Any, uid: str, created: datetime | None) -> ChunkSet:
    return ChunkSet(
        uid,
        harness.gen(1),
        (
            ChunkRow(
                uid=uid,
                generation=harness.gen(1),
                chunk_index=0,
                source_start=0,
                source_end=5,
                vector=X,
                filters=PUBLIC,
                created=created,
                modified=created,
            ),
        ),
    )


def search(harness: Any, table: Any, *ranges: DateRange) -> list[str]:
    predicate = Predicate(harness.site_id, UNRESTRICTED, ANY_TIME, ranges=ranges)
    page = harness.backend.search_vector(table, predicate, Y, limit=10)
    return sorted(hit.uid for hit in page.hits)


AFTER = DateRange("created", datetime(2026, 3, 1, tzinfo=UTC), None)
BEFORE = DateRange("modified", None, datetime(2026, 3, 1, tzinfo=UTC))


def test_ranges_of_created_and_modified_narrow_the_chunks(harness: Any) -> None:
    table = chunks_table_name(harness.site_id)
    harness.backend.ensure_chunks_table(table, DIMENSION)
    harness.write(harness.record("old"), harness.record("new"), harness.record("none"))
    harness.backend.replace_chunk_sets(
        table,
        harness.table,
        [
            chunk_set(harness, "old", datetime(2026, 1, 1, tzinfo=UTC)),
            chunk_set(harness, "new", CREATED),
            chunk_set(harness, "none", None),
        ],
    )
    # A row without a date is never left out by a range.
    assert search(harness, table, AFTER) == ["new", "none"]
    assert search(harness, table, BEFORE) == ["none", "old"]


def test_a_chunks_table_without_the_dates_drops_only_their_range(
    harness: Any,
) -> None:
    table = make(
        harness,
        chunks_table_name(harness.site_id),
        chunks_schema_before_dates(DIMENSION),
    )
    harness.write(harness.record("a"), harness.record("b"))
    harness.backend.replace_chunk_sets(
        table,
        harness.table,
        [chunk_set(harness, "a", CREATED), chunk_set(harness, "b", None)],
    )
    # The dates the rows were given were dropped with the columns.
    assert search(harness, table) == ["a", "b"]
    assert search(harness, table, AFTER, BEFORE) == ["a", "b"]
    # An effective range still applies (the column is there).
    gone = DateRange("effective", None, datetime(2000, 1, 1, tzinfo=UTC))
    assert search(harness, table, gone, AFTER) == ["a", "b"]
    # Once the columns are there, the range applies to the rows written then.
    harness.backend.add_chunk_columns(table, DIMENSION)
    harness.write(harness.record("c", 2), harness.record("d", 2))
    harness.backend.replace_chunk_sets(
        table,
        harness.table,
        [
            replace_set(chunk_set(harness, "c", datetime(2020, 1, 1, tzinfo=UTC)), 2),
            replace_set(chunk_set(harness, "d", CREATED), 2),
        ],
    )
    assert search(harness, table, AFTER) == ["a", "b", "d"]


def replace_set(item: ChunkSet, generation: int) -> ChunkSet:
    gen = f"{generation:016x}"
    return ChunkSet(
        item.uid, gen, tuple(replace(row, generation=gen) for row in item.rows)
    )
