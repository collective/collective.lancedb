"""A reader's handle and another process's writes, on a real LanceDB
directory (spec 03, 4.2): the reader sees a write once the tracker refreshed
after the publish, not before, and a reader that is behind answers from one
whole older version."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.freshness import FreshnessTracker
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.state import PublishedVersion
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/sites/My-Site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 4, 11, tzinfo=UTC)
T0 = 1_800_000_000.0

# Another interpreter writes: its own LanceDB handles, as a writer process
# has. Prints the table's version after each batch.
_WRITER = """
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord, FilterColumns
from collective.lancedb.backend.records import WriteBatch

uri, table, prefix, batches, size = sys.argv[1:6]
backend = EmbeddedBackend(Path(uri))
for b in range(int(batches)):
    records = tuple(
        DocumentRecord(
            "/sites/My-Site", f"{prefix}{b}-{i}", "0" * 15 + "1", "T", None, "B",
            FilterColumns(("a",), None, None),
            body_version=1, body_contract=1)
        for i in range(int(size))
    )
    backend.apply(table, WriteBatch(upserts=records, indexed_at=datetime.now(UTC)))
    print(json.dumps({"version": backend.version(table)}), flush=True)
backend.close()
"""


def write_in_other_process(
    uri: Path, prefix: str, *, batches: int = 1, size: int = 1
) -> list[int]:
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _WRITER,
            str(uri),
            TABLE,
            prefix,
            str(batches),
            str(size),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return [
        json.loads(line)["version"]
        for line in done.stdout.splitlines()
        if line.startswith("{")
    ]


def published(version: int, written_at: float = T0) -> PublishedVersion:
    return PublishedVersion(TABLE, version, written_at, 1)


@pytest.fixture
def uri(tmp_path: Path) -> Path:
    path = tmp_path / "lancedb"
    writer = EmbeddedBackend(path)
    writer.ensure_table(TABLE)
    record = DocumentRecord(
        SITE,
        "u0",
        "0" * 15 + "1",
        "T",
        None,
        "B",
        FilterColumns(("a",), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )
    writer.apply(TABLE, WriteBatch(upserts=(record,), indexed_at=NOW))
    writer.close()
    return path


@pytest.fixture
def reader(uri: Path) -> Iterator[ReadOnlyBackend]:
    backend = ReadOnlyBackend(uri)
    yield backend
    backend.close()


def uids(reader: ReadOnlyBackend, *wanted: str) -> set[str]:
    return set(reader.row_states(TABLE, list(wanted)))


def test_reader_sees_other_process_write_after_publish(
    uri: Path, reader: ReadOnlyBackend
) -> None:
    tracker = FreshnessTracker()
    first = tracker.ensure_fresh(reader, TABLE, None, now=T0)
    assert first.state == "current"
    [version] = write_in_other_process(uri, "w")
    assert version > first.opened
    seen = tracker.ensure_fresh(reader, TABLE, published(version, T0 + 1), now=T0 + 2)
    assert (seen.opened, seen.state) == (version, "current")
    assert uids(reader, "u0", "w0-0") == {"u0", "w0-0"}


def test_reader_does_not_see_without_refresh(
    uri: Path, reader: ReadOnlyBackend
) -> None:
    tracker = FreshnessTracker()
    first = tracker.ensure_fresh(reader, TABLE, None, now=T0)
    [version] = write_in_other_process(uri, "w")
    # Not published yet: the reader's version is the published one.
    quiet = tracker.ensure_fresh(reader, TABLE, published(first.opened), now=T0 + 0.3)
    assert quiet.opened == first.opened
    assert uids(reader, "u0", "w0-0") == {"u0"}
    # Published, but the reader refreshed less than the minimum ago.
    early = tracker.ensure_fresh(reader, TABLE, published(version), now=T0 + 0.6)
    assert (early.opened, early.state) == (first.opened, "catching_up")
    assert uids(reader, "u0", "w0-0") == {"u0"}


def test_stale_answer_is_old_version_not_partial(
    uri: Path, reader: ReadOnlyBackend
) -> None:
    tracker = FreshnessTracker()
    first = tracker.ensure_fresh(reader, TABLE, None, now=T0)
    versions = write_in_other_process(uri, "w", batches=2, size=20)
    written = [f"w{b}-{i}" for b in range(2) for i in range(20)]
    behind = tracker.ensure_fresh(
        reader, TABLE, published(versions[-1], T0), now=T0 + 0.5
    )
    assert behind.state == "catching_up"
    # The whole first version, and nothing of either later batch.
    assert reader.count_rows(TABLE) == 1
    assert uids(reader, "u0", *written) == {"u0"}
    assert behind.opened == first.opened
    caught = tracker.ensure_fresh(
        reader, TABLE, published(versions[-1], T0), now=T0 + 2
    )
    assert caught.opened == versions[-1]
    assert reader.count_rows(TABLE) == 41
    assert uids(reader, "u0", *written) == {"u0", *written}
