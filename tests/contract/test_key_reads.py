"""Bounded reads of row keys for reconciliation (spec 11, 4.9.2).

The documents' keys are read in uid order after a cursor, and the chunks'
keys of some uids in (uid, chunk_index) order, each stopped by the
backend at a number of rows; ``cut`` says the limit stopped it. Rows of
a duplicated uid are all returned: choosing among them is the caller's.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import chunks_table_name

PUBLIC = FilterColumns(("Anonymous",), None, None)


def keys(page: Any) -> list[tuple[str, ...]]:
    return [(row.uid, row.generation) for row in page.rows]


def test_document_keys_come_in_uid_order_after_the_cursor(harness: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ("c", "a", "e", "b", "d")))
    page = harness.backend.scan_document_keys(
        harness.table, harness.site_id, after_uid=None, limit=3
    )
    assert [row.uid for row in page.rows] == ["a", "b", "c"]
    assert page.cut
    page = harness.backend.scan_document_keys(
        harness.table, harness.site_id, after_uid="c", limit=3
    )
    assert [row.uid for row in page.rows] == ["d", "e"]
    assert not page.cut


def test_document_keys_carry_the_state_and_versions(harness: Any) -> None:
    harness.write(
        dataclasses.replace(harness.record("a"), body_version=7, body_contract=2),
        harness.tombstone("b"),
    )
    (a, b) = harness.backend.scan_document_keys(
        harness.table, harness.site_id, after_uid=None, limit=5
    ).rows
    assert (a.uid, a.is_deleted, a.body_version, a.body_contract) == ("a", False, 7, 2)
    assert (b.uid, b.is_deleted, b.body_version) == ("b", True, None)


def test_document_keys_keep_the_rows_of_a_duplicated_uid(harness: Any) -> None:
    harness.write(harness.record("a"), harness.record("b"))
    harness.add_raw_duplicate(harness.record("a", 2))
    page = harness.backend.scan_document_keys(
        harness.table, harness.site_id, after_uid=None, limit=2
    )
    # The limit counts rows: the two rows of "a" fill it.
    assert [row.uid for row in page.rows] == ["a", "a"]
    assert page.cut


def test_document_keys_are_of_one_site(harness: Any) -> None:
    harness.write(harness.record("a"))
    harness.write(harness.record("b", site_id="/other"))
    page = harness.backend.scan_document_keys(
        harness.table, harness.site_id, after_uid=None, limit=5
    )
    assert [row.uid for row in page.rows] == ["a"]


def test_the_limit_must_be_positive(harness: Any) -> None:
    with pytest.raises(ValueError):
        harness.backend.scan_document_keys(
            harness.table, harness.site_id, after_uid=None, limit=0
        )


@pytest.fixture
def chunks(harness: Any) -> Any:
    table = chunks_table_name(harness.site_id)
    harness.backend.ensure_chunks_table(table, 3)
    return table


def chunk_set(harness: Any, uid: str, count: int) -> ChunkSet:
    rows = tuple(
        ChunkRow(
            uid=uid,
            generation=harness.gen(1),
            chunk_index=index,
            source_start=index,
            source_end=index + 1,
            vector=(1.0, 0.0, 0.0),
            filters=PUBLIC,
            body_version=5,
            body_contract=1,
            chunk_total=count,
        )
        for index in range(count)
    )
    return ChunkSet(uid, harness.gen(1), rows)


def test_chunk_keys_come_in_uid_and_index_order(harness: Any, chunks: Any) -> None:
    harness.write(harness.record("a"), harness.record("b"))
    harness.backend.replace_chunk_sets(
        chunks, harness.table, [chunk_set(harness, "b", 2), chunk_set(harness, "a", 3)]
    )
    harness.backend.refresh(chunks)
    page = harness.backend.chunk_keys(chunks, ["a", "b"], limit=4)
    assert [(row.uid, row.chunk_index) for row in page.rows] == [
        ("a", 0),
        ("a", 1),
        ("a", 2),
        ("b", 0),
    ]
    assert page.cut
    first = page.rows[0]
    assert (first.body_version, first.body_contract, first.chunk_total) == (5, 1, 3)
    page = harness.backend.chunk_keys(chunks, ["b"], limit=4)
    assert [(row.uid, row.chunk_index) for row in page.rows] == [("b", 0), ("b", 1)]
    assert not page.cut
    assert harness.backend.chunk_keys(chunks, [], limit=4).rows == ()


def test_document_keys_of_some_uids_stop_at_the_limit(harness: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ("a", "b", "c")))
    harness.add_raw_duplicate(harness.record("a", 2))
    page = harness.backend.document_keys(
        harness.table, harness.site_id, ["a", "c"], limit=5
    )
    assert sorted(row.uid for row in page.rows) == ["a", "a", "c"]
    assert not page.cut
    page = harness.backend.document_keys(
        harness.table, harness.site_id, ["a", "c"], limit=2
    )
    assert len(page.rows) == 2 and page.cut
    assert (
        harness.backend.document_keys(harness.table, harness.site_id, [], limit=2).rows
        == ()
    )


def test_live_rows_are_counted_without_tombstones(harness: Any) -> None:
    harness.write(harness.record("a"), harness.record("b"), harness.tombstone("c"))
    harness.write(harness.record("d", site_id="/other"))
    assert harness.backend.count_live_rows(harness.table, harness.site_id) == 2
