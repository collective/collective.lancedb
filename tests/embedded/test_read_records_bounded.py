"""Reading the newest record of a few uids materializes one row per uid.

After a bounded key read, the vector reconciliation reads the bodies of
its candidates with ``read_records(uids=...)``. A uid with many copies
of its row must not bring them all out of LanceDB: the newest is chosen
there, by (generation, indexed_at), a tombstone included (spec 11 M4-8).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.rows import tombstone_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema

pytestmark = pytest.mark.lancedb

SITE = "/plone"
WHEN = datetime(2026, 11, 20, tzinfo=UTC)


def record(uid: str, generation: int, body: str) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        uid,
        f"{generation:016x}",
        "t",
        None,
        body,
        FilterColumns(("Anonymous",), None, None),
        body_version=generation,
        body_contract=1,
    )


@pytest.fixture
def table(tmp_path: Path) -> Iterator[tuple[EmbeddedBackend, Any, list[int]]]:
    backend = EmbeddedBackend(tmp_path / "db")
    name = documents_table_name(SITE)
    backend.ensure_table(name)
    raw = lancedb.connect(str(tmp_path / "db")).open_table(name)
    rows = [document_row(record("many", g, f"body {g}"), WHEN) for g in range(1, 60)]
    rows.append(document_row(record("other", 1, "other body"), WHEN))
    rows += [document_row(record("gone", g, "old"), WHEN) for g in range(1, 5)]
    rows.append(tombstone_row(Tombstone(SITE, "gone", f"{9:016x}"), WHEN))
    raw.add(pa.Table.from_pylist(rows, schema=table_schema()))
    backend.refresh(name)
    materialized: list[int] = []
    original = backend._handle

    def counting(table_name: Any) -> Any:
        handle = original(table_name)

        class Query:
            def __init__(self, inner: Any) -> None:
                self.inner = inner

            def __getattr__(self, attr: str) -> Any:
                value = getattr(self.inner, attr)
                if attr == "to_list":

                    def to_list() -> Any:
                        found = value()
                        materialized.append(len(found))
                        return found

                    return to_list
                if callable(value):
                    return lambda *a, **k: Query(value(*a, **k))
                return value

        class Handle:
            def __getattr__(self, attr: str) -> Any:
                value = getattr(handle, attr)
                if attr == "search":
                    return lambda *a, **k: Query(value(*a, **k))
                return value

        return Handle()

    backend._handle = counting  # type: ignore[method-assign]
    yield backend, name, materialized
    backend.close()


def test_the_newest_copy_is_read_without_the_others(table: Any) -> None:
    backend, name, materialized = table
    (found,) = backend.read_records(name, SITE, uids=["many"], limit=1)
    assert found.body == "body 59"
    # One row per uid comes out of LanceDB, whatever the copies.
    assert max(materialized) <= 1


def test_a_newest_tombstone_means_no_record(table: Any) -> None:
    backend, name, materialized = table
    found = backend.read_records(name, SITE, uids=["gone", "other"], limit=2)
    assert [record.uid for record in found] == ["other"]
    assert max(materialized) <= 1


def test_the_records_come_in_uid_order(table: Any) -> None:
    backend, name, _ = table
    found = backend.read_records(name, SITE, uids=["other", "many"], limit=2)
    assert [record.uid for record in found] == ["many", "other"]


def test_the_limit_counts_records(table: Any) -> None:
    backend, name, _ = table
    found = backend.read_records(name, SITE, uids=["other", "many"], limit=1)
    assert [record.uid for record in found] == ["many"]


def test_the_state_only_read_is_bounded_too(table: Any) -> None:
    backend, name, materialized = table
    found = backend.read_records(
        name, SITE, uids=["many", "other"], limit=2, with_body=False
    )
    assert [(record.uid, record.generation) for record in found] == [
        ("many", f"{59:016x}"),
        ("other", f"{1:016x}"),
    ]
    assert all(record.body == "" for record in found)
    assert max(materialized) <= 1
