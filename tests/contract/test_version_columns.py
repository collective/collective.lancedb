"""The body version and the extraction contract travel with each row.

A document row carries the version of the body it holds and the contract
number of the code that extracted it; a chunk row carries the same pair,
copied from the document row it was made from, and the size of its set.
The pair must survive every write and every read back, and a filter-only
write must leave it as it was (spec 11, W0).
"""

from __future__ import annotations

import dataclasses
from typing import Any

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import DOCUMENTS_SCHEMA
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import chunks_table_name

PUBLIC = FilterColumns(("Anonymous",), None, None)


def versioned(harness: Any, uid: str, generation: int = 1, **kw: Any) -> Any:
    return dataclasses.replace(
        harness.record(uid, generation, **kw), body_version=11, body_contract=2
    )


def stored(harness: Any, uid: str) -> Any:
    harness.backend.refresh(harness.table)
    (record,) = harness.backend.read_records(
        harness.table, harness.site_id, uids=[uid], limit=5
    )
    return record


def test_the_schemas_have_the_version_columns() -> None:
    assert DOCUMENTS_SCHEMA.field("body_version").nullable
    assert DOCUMENTS_SCHEMA.field("body_contract").nullable
    schema = chunks_schema(3)
    for name in ("body_version", "body_contract", "chunk_total"):
        assert schema.field(name).nullable, name


def test_a_document_keeps_its_version_and_contract(harness: Any) -> None:
    harness.write(versioned(harness, "u1"))
    record = stored(harness, "u1")
    assert (record.body_version, record.body_contract) == (11, 2)


def test_a_filter_update_keeps_the_version(harness: Any) -> None:
    harness.write(versioned(harness, "u1"))
    harness.write(harness.filters("u1", 2, acl=("Member",)))
    record = stored(harness, "u1")
    assert record.filters.allowed_roles_and_users == ("Member",)
    assert (record.body_version, record.body_contract) == (11, 2)


def test_a_record_without_a_version_is_not_written(harness: Any) -> None:
    import pytest

    for missing in ({"body_version": None}, {"body_contract": None}):
        record = dataclasses.replace(versioned(harness, "u1"), **missing)
        with pytest.raises(ValueError):
            harness.write(record)
    assert harness.texts("u1") == {}


def test_a_row_written_before_the_columns_reads_back_without_them(
    harness: Any,
) -> None:
    from collective.lancedb.backend.rows import document_row

    # A row as code from before the columns wrote it: the read back keeps
    # the missing values, and no search uses the row.
    row = document_row(versioned(harness, "u1"), harness.now)
    row["body_version"] = None
    row["body_contract"] = None
    harness._raw(harness.table, row)
    harness.backend.refresh(harness.table)
    record = stored(harness, "u1")
    assert (record.body_version, record.body_contract) == (None, None)


def test_a_vector_hit_carries_the_chunk_version(harness: Any) -> None:
    table = chunks_table_name(harness.site_id)
    harness.backend.ensure_chunks_table(table, 3)
    harness.write(versioned(harness, "u1"))
    row = ChunkRow(
        uid="u1",
        generation=harness.gen(1),
        chunk_index=0,
        source_start=0,
        source_end=4,
        vector=(1.0, 0.0, 0.0),
        filters=PUBLIC,
        body_version=11,
        body_contract=2,
        chunk_total=1,
    )
    harness.backend.replace_chunk_sets(
        table, harness.table, [ChunkSet("u1", harness.gen(1), (row,))]
    )
    harness.backend.refresh(table)
    page = harness.backend.search_vector(
        table,
        Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME),
        (1.0, 0.0, 0.0),
        limit=5,
    )
    (hit,) = page.hits
    assert (hit.body_version, hit.body_contract) == (11, 2)


def test_the_duplicate_repair_keeps_each_body_with_its_version(harness: Any) -> None:
    # Two rows for one uid, each with its own body and version (W-7).
    harness.write(versioned(harness, "u1", 2, body="older body"))
    harness.add_raw_duplicate(
        dataclasses.replace(
            harness.record("u1", 3, body="newer body"), body_version=33, body_contract=2
        )
    )
    # The filter-update branch keeps the newest row, body and version.
    harness.write(harness.filters("u1", 4, acl=("Member",)))
    record = stored(harness, "u1")
    assert (record.body, record.body_version) == ("newer body", 33)
    # The record branch writes the record's own pair.
    harness.add_raw_duplicate(versioned(harness, "u1", 5, body="copy"))
    harness.write(
        dataclasses.replace(
            harness.record("u1", 6, body="written"), body_version=66, body_contract=2
        )
    )
    record = stored(harness, "u1")
    assert (record.body, record.body_version) == ("written", 66)


def test_a_snippet_text_comes_only_from_a_current_row(harness: Any) -> None:
    from collective.lancedb.backend.predicate import ANY_TIME
    from collective.lancedb.backend.predicate import UNRESTRICTED
    from collective.lancedb.backend.predicate import Predicate
    from collective.lancedb.security.current import CurrentVersions

    # The current body, and beside it an older body with a newer
    # generation (a filter update on a stale row, say).
    harness.write(versioned(harness, "u1", 1, body="current body"))
    harness.add_raw_duplicate(
        dataclasses.replace(
            harness.record("u1", 5, body="older body"), body_version=3, body_contract=2
        )
    )
    predicate = Predicate(
        site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME, uids=("u1",)
    )
    current = CurrentVersions(versions={"u1": 11}, contract=2)
    texts = harness.backend.fetch_texts(harness.table, predicate, current=current)
    assert texts["u1"].body == "current body"
    # A version that no row has: no text at all.
    gone = CurrentVersions(versions={"u1": 99}, contract=2)
    assert harness.backend.fetch_texts(harness.table, predicate, current=gone) == {}
