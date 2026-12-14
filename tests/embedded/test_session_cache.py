"""The connection's caches get this package's capacities.

lancedb's default session allows large caches (6 GiB of index details and
1 GiB of metadata in 0.41): a writer that keeps writing one row at a time
grows towards them, and maintenance does not give it back. The package
passes smaller capacities, explicitly, to the connection.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

NOW = datetime(2026, 11, 19, tzinfo=UTC)
ACL = FilterColumns(("a",), None, None)
TABLE = documents_table_name("/a")


def test_the_limits_are_256_mib_of_index_details_and_64_mib_of_metadata() -> None:
    # 64 MiB of index details made vector search slower on a site of
    # 100,000 documents; 256 MiB did not (docs/compat/search-cache.md).
    assert embedded.INDEX_CACHE_BYTES == 256 * 2**20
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


def test_the_connection_gets_a_session_with_both_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both limits are passed, each by its own argument, and the session
    # made with them is the one given to the connection.
    import lancedb

    made: list[tuple[object, dict[str, object]]] = []
    connected: list[object] = []
    real_session, real_connect = lancedb.Session, lancedb.connect

    def session(**kwargs: object) -> object:
        found = real_session(**kwargs)  # type: ignore[arg-type]
        made.append((found, kwargs))
        return found

    def connect(uri: str, **kwargs: object) -> object:
        connected.append(kwargs.get("session"))
        return real_connect(uri, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(lancedb, "Session", session)
    monkeypatch.setattr(lancedb, "connect", connect)
    backend = EmbeddedBackend(tmp_path / "db")
    try:
        backend.ensure_table(TABLE)
    finally:
        backend.close()
    ((found, kwargs),) = made
    assert kwargs == {
        "index_cache_size_bytes": embedded.INDEX_CACHE_BYTES,
        "metadata_cache_size_bytes": embedded.METADATA_CACHE_BYTES,
    }
    assert connected == [found]


def test_the_cache_stays_within_the_limits_while_writing_one_row_at_a_time(
    backend: EmbeddedBackend, small_limits: int
) -> None:
    # 150 single writes: an unbounded session caches about 20 MB here.
    backend.ensure_table(TABLE)
    records = tuple(
        DocumentRecord(
            "/a",
            f"u{n}",
            f"{n:016x}",
            "T",
            None,
            "B",
            ACL,
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        for n in range(200)
    )
    backend.apply(TABLE, WriteBatch(upserts=records, indexed_at=NOW))
    for n in range(150):
        update = FilterUpdate("/a", f"u{n}", f"{1000 + n:016x}", ACL)
        backend.apply(TABLE, WriteBatch(filter_updates=(update,), indexed_at=NOW))
    assert backend.session is not None
    # The connection really uses it: an unused session holds no item (its
    # size is not 0 even then) ...
    assert backend.session.approx_num_items > 0
    # ... and keeps within the limits (unlimited by this package's values,
    # the cache held about 20 MB here).
    assert backend.session.size_bytes <= small_limits
