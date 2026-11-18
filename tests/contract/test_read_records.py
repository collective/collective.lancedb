"""The writer's reads of a whole table: the records and their keys."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest


def uids_of(records: list[Any]) -> list[str]:
    return [record.uid for record in records]


def test_read_records_is_ordered_and_complete(harness: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ["u3", "u1", "u2"]))
    backend, table, site = harness.backend, harness.table, harness.site_id
    first = backend.read_records(table, site, limit=2)
    rest = backend.read_records(table, site, after_uid=first[-1].uid, limit=2)
    assert uids_of(first) == ["u1", "u2"]
    assert uids_of(rest) == ["u3"]
    assert backend.read_records(table, site, after_uid="u3", limit=2) == []


def test_read_records_returns_what_was_written(harness: Any) -> None:
    effective = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    record = harness.record(
        "u1",
        7,
        title="T",
        description=None,
        body="B",
        acl=("Anonymous", "user:x"),
        effective=effective,
    )
    harness.write(record)
    [read] = harness.backend.read_records(harness.table, harness.site_id, limit=5)
    assert read == record


def test_read_records_after_uid_is_exclusive(harness: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ["a", "b", "c"]))
    found = harness.backend.read_records(
        harness.table, harness.site_id, after_uid="b", limit=10
    )
    assert uids_of(found) == ["c"]


def test_read_records_by_uids(harness: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ["a", "b", "c"]))
    backend, table, site = harness.backend, harness.table, harness.site_id
    assert uids_of(
        backend.read_records(table, site, uids=["c", "a", "x"], limit=10)
    ) == [
        "a",
        "c",
    ]
    assert backend.read_records(table, site, uids=[], limit=10) == []


def test_read_records_skips_tombstones(harness: Any) -> None:
    harness.write(harness.record("a"), harness.tombstone("b"), harness.record("c"))
    found = harness.backend.read_records(harness.table, harness.site_id, limit=1)
    # The limit counts records: a tombstone does not end the read early.
    assert uids_of(found) == ["a"]
    rest = harness.backend.read_records(
        harness.table, harness.site_id, after_uid="a", limit=1
    )
    assert uids_of(rest) == ["c"]


def test_read_records_other_site_not_returned(harness: Any) -> None:
    harness.write(harness.record("a"))
    harness.write(harness.record("b", site_id="/sites/Other"))
    backend, table = harness.backend, harness.table
    assert uids_of(backend.read_records(table, harness.site_id, limit=10)) == ["a"]
    assert backend.row_keys(table, harness.site_id) == [("a", harness.gen(1))]


def test_read_records_of_a_duplicated_uid_is_the_newest(harness: Any) -> None:
    harness.write(harness.record("a", 2, title="new"))
    harness.add_raw_duplicate(harness.record("a", 1, title="old"))
    [read] = harness.backend.read_records(harness.table, harness.site_id, limit=10)
    assert (read.generation, read.title) == (harness.gen(2), "new")
    assert harness.backend.row_keys(harness.table, harness.site_id) == [
        ("a", harness.gen(2))
    ]


def test_read_records_needs_a_positive_limit(harness: Any) -> None:
    with pytest.raises(ValueError):
        harness.backend.read_records(harness.table, harness.site_id, limit=0)


def test_row_keys_lists_uid_and_generation(harness: Any) -> None:
    harness.write(
        harness.record("b", 3), harness.record("a", 2), harness.tombstone("c", 4)
    )
    assert harness.backend.row_keys(harness.table, harness.site_id) == [
        ("a", harness.gen(2)),
        ("b", harness.gen(3)),
    ]


def test_read_only_backend_can_read_records(harness: Any) -> None:
    harness.write(harness.record("a"), harness.record("b"))
    reader = harness.reader()
    backend, table, site = harness.backend, harness.table, harness.site_id
    assert reader.read_records(table, site, limit=10) == backend.read_records(
        table, site, limit=10
    )
    assert reader.row_keys(table, site) == backend.row_keys(table, site)
