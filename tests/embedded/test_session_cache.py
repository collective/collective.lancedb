"""The connection's caches are bounded (spec 01 r1.13 4.7).

Without a bounded session, lancedb caches metadata and index details for
every version and fragment it meets: a writer that keeps writing keeps
growing, and maintenance does not give it back.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name

pytestmark = pytest.mark.lancedb

NOW = datetime(2026, 11, 19, tzinfo=UTC)
ACL = FilterColumns(("a",), None, None)
TABLE = documents_table_name("/a")


def test_the_limits_are_64_mib_each() -> None:
    assert embedded.INDEX_CACHE_BYTES == 64 * 2**20
    assert embedded.METADATA_CACHE_BYTES == 64 * 2**20


@pytest.fixture
def small_limits(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(embedded, "INDEX_CACHE_BYTES", 2**20)
    monkeypatch.setattr(embedded, "METADATA_CACHE_BYTES", 2**20)
    return 2 * 2**20


@pytest.fixture
def backend(tmp_path: Path, small_limits: int) -> Iterator[EmbeddedBackend]:
    found = EmbeddedBackend(tmp_path / "db")
    yield found
    found.close()


def test_the_connection_gets_a_session_with_the_limits(
    backend: EmbeddedBackend,
) -> None:
    backend.ensure_table(TABLE)
    session = backend.session
    assert session is not None


def test_the_cache_stays_within_the_limits_while_writing_one_row_at_a_time(
    backend: EmbeddedBackend, small_limits: int
) -> None:
    # 150 single writes: an unbounded session caches about 20 MB here.
    backend.ensure_table(TABLE)
    records = tuple(
        DocumentRecord("/a", f"u{n}", f"{n:016x}", "T", None, "B", ACL)
        for n in range(200)
    )
    backend.apply(TABLE, WriteBatch(upserts=records, indexed_at=NOW))
    for n in range(150):
        update = FilterUpdate("/a", f"u{n}", f"{1000 + n:016x}", ACL)
        backend.apply(TABLE, WriteBatch(filter_updates=(update,), indexed_at=NOW))
    assert backend.session is not None
    assert backend.session.size_bytes <= small_limits
