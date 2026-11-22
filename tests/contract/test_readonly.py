from __future__ import annotations

from typing import Any

import pytest
from tests.versions import ANY_ROW

from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name


def writes(harness: Any, reader: Any) -> list[Any]:
    table = harness.table
    return [
        lambda: reader.ensure_table(table),
        lambda: reader.ensure_table(documents_table_name("/sites/New")),
        lambda: reader.drop_table(table),
        lambda: reader.apply(
            table, WriteBatch(upserts=(harness.record("x"),), indexed_at=harness.now)
        ),
        lambda: reader.delete_rows(table, ["u1"]),
        lambda: reader.maintain(table, MaintenancePolicy(retention_seconds=900)),
    ]


def test_every_write_method_raises_read_only(harness: Any) -> None:
    harness.write(harness.record("u1"))
    reader = harness.reader()
    assert reader.read_only
    assert not harness.backend.read_only
    for write in writes(harness, reader):
        with pytest.raises(ReadOnlyError):
            write()


def test_writes_do_not_change_version(harness: Any) -> None:
    harness.write(harness.record("u1"))
    reader = harness.reader()
    version = harness.backend.refresh(harness.table)
    for write in writes(harness, reader):
        with pytest.raises(ReadOnlyError):
            write()
    assert harness.backend.refresh(harness.table) == version
    assert harness.backend.count_rows(harness.table) == 1
    assert not harness.backend.table_exists(documents_table_name("/sites/New"))


def test_reads_match_the_writable_backend(harness: Any) -> None:
    harness.write(
        harness.record("u1", 2, acl=("a",)),
        harness.record("u2"),
        harness.tombstone("u3"),
    )
    reader = harness.reader()
    backend = harness.backend
    table = harness.table
    uids = ["u1", "u2", "u3", "nope"]
    predicate = Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)
    assert reader.list_uids(table, predicate, limit=10) == backend.list_uids(
        table, predicate, limit=10
    )
    assert reader.row_states(table, uids) == backend.row_states(table, uids)
    by_uid = Predicate(
        site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME, uids=tuple(uids)
    )
    assert reader.fetch_texts(table, by_uid, current=ANY_ROW) == backend.fetch_texts(
        table, by_uid, current=ANY_ROW
    )
    assert reader.count_rows(table) == backend.count_rows(table)
    assert reader.unindexed_rows(table) == backend.unindexed_rows(table)
    assert reader.index_segments(table) == backend.index_segments(table)
    assert reader.fragment_count(table) == backend.fragment_count(table)
    assert reader.find_duplicate_uids(table, limit=5) == backend.find_duplicate_uids(
        table, limit=5
    )
    assert reader.list_tables() == backend.list_tables()
    assert reader.table_exists(table)


def test_refresh_is_allowed(harness: Any) -> None:
    harness.write(harness.record("u1"))
    reader = harness.reader()
    before = reader.version(harness.table)
    harness.write(harness.record("u2"))
    assert reader.refresh(harness.table) == harness.backend.version(harness.table)
    assert reader.refresh(harness.table) > before
    assert "u2" in reader.row_states(harness.table, ["u2"])
