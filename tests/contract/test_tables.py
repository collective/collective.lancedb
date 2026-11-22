from __future__ import annotations

from typing import Any

import pytest
from tests.versions import ANY_ROW

from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name


def test_ensure_table_is_idempotent(harness: Any) -> None:
    harness.write(harness.record("u1"))
    version = harness.backend.version(harness.table)
    harness.backend.ensure_table(harness.table)
    assert harness.backend.table_exists(harness.table)
    assert harness.backend.count_rows(harness.table) == 1
    assert harness.backend.version(harness.table) == version


def test_reads_on_missing_table_raise_table_missing(harness: Any) -> None:
    backend = harness.backend
    missing = documents_table_name("/sites/Missing")
    predicate = Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)
    reads = [
        lambda: backend.list_uids(missing, predicate, limit=10),
        lambda: backend.row_states(missing, ["u1"]),
        lambda: backend.count_rows(missing),
        lambda: backend.unindexed_rows(missing),
        lambda: backend.index_segments(missing),
        lambda: backend.find_duplicate_uids(missing, limit=10),
        lambda: backend.fetch_texts(
            missing,
            Predicate(
                site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME, uids=("u1",)
            ),
            current=ANY_ROW,
        ),
        lambda: backend.version(missing),
        lambda: backend.refresh(missing),
    ]
    for read in reads:
        with pytest.raises(TableMissing):
            read()
    assert not backend.table_exists(missing)


def test_apply_on_missing_table_does_not_create_it(harness: Any) -> None:
    missing = documents_table_name("/sites/Missing")
    with pytest.raises(TableMissing):
        harness.backend.apply(
            missing, WriteBatch(upserts=(harness.record("u1"),), indexed_at=harness.now)
        )
    assert not harness.backend.table_exists(missing)


def test_ensure_table_rejects_other_schema(harness: Any) -> None:
    other = documents_table_name("/sites/Other")
    harness.create_foreign_table(other)
    with pytest.raises(SchemaMismatch):
        harness.backend.ensure_table(other)


def test_drop_table_then_table_exists_is_false(harness: Any) -> None:
    other = documents_table_name("/sites/Other")
    harness.backend.ensure_table(other)
    assert other in harness.backend.list_tables()
    harness.backend.drop_table(other)
    assert not harness.backend.table_exists(other)
    assert other not in harness.backend.list_tables()
    harness.backend.drop_table(other)  # nothing to drop: no error


def test_list_tables_is_in_name_order(harness: Any) -> None:
    for site in ("/sites/Zeta", "/sites/Alpha"):
        harness.backend.ensure_table(documents_table_name(site))
    tables = harness.backend.list_tables()
    assert tables == sorted(tables)
    assert harness.table in tables
