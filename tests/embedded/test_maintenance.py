"""Maintenance of a real table (spec 03 5.2)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.embedded.test_embedded import TABLE
from tests.embedded.test_embedded import record
from tests.embedded.test_embedded import write

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import MaintenancePolicy

pytestmark = pytest.mark.lancedb


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[EmbeddedBackend]:
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_table(TABLE)
    yield backend
    backend.close()


def test_cleanup_keeps_versions_inside_retention(backend: EmbeddedBackend) -> None:
    for generation in range(1, 4):
        write(backend, record(f"u{generation}", generation))
    old = backend.version(TABLE)
    report = backend.maintain(TABLE, MaintenancePolicy(retention_seconds=300))
    # Every version is younger than the retention: readers still at an
    # older version keep their files.
    assert report.versions_removed == 0
    assert old < report.version_after


def test_cleanup_removes_older_versions(backend: EmbeddedBackend) -> None:
    for generation in range(1, 4):
        write(backend, record(f"u{generation}", generation))
    # Zero retention is for a table nobody reads yet; here it makes every
    # older version old enough without waiting.
    policy = MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
    report = backend.maintain(TABLE, policy)
    assert report.versions_removed > 0
    assert backend.count_rows(TABLE) == 3


def test_search_results_unchanged_by_maintenance(backend: EmbeddedBackend) -> None:
    from datetime import UTC
    from datetime import datetime

    from tests.embedded.test_embedded import SITE

    from collective.lancedb.backend.predicate import ANY_TIME
    from collective.lancedb.backend.predicate import UNRESTRICTED
    from collective.lancedb.backend.predicate import Predicate
    from collective.lancedb.backend.records import DocumentRecord
    from collective.lancedb.backend.records import FilterColumns
    from collective.lancedb.backend.records import Tombstone
    from collective.lancedb.backend.records import WriteBatch
    from collective.lancedb.text.syntax import parse_catalog_text

    now = datetime(2026, 4, 11, tzinfo=UTC)
    words = ("kumquat", "pomelo", "yuzu", "sudachi")

    def doc(n: int, generation: int, body: str) -> DocumentRecord:
        return DocumentRecord(
            SITE,
            f"u{n:02d}",
            f"{generation:016x}",
            f"Title {n}",
            None,
            body,
            FilterColumns(("a",), None, None),
        )

    # Several versions: first writes, rewrites, and deletes.
    for start in range(0, 24, 6):
        batch = tuple(
            doc(n, 1, f"{words[n % 4]} {words[(n + 1) % 4]}")
            for n in range(start, start + 6)
        )
        backend.apply(TABLE, WriteBatch(upserts=batch, indexed_at=now))
    backend.apply(
        TABLE,
        WriteBatch(
            upserts=tuple(doc(n, 2, "kumquat only") for n in range(0, 24, 5)),
            deletes=tuple(Tombstone(SITE, f"u{n:02d}", "0" * 15 + "3") for n in (3, 7)),
            indexed_at=now,
        ),
    )
    everyone = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME)
    queries = ("kumquat", "pomelo AND yuzu", '"kumquat only"', "sudachi OR yuzu")

    def answers() -> dict[str, list[str]]:
        found = {}
        for query in queries:
            node = parse_catalog_text(query).node
            assert node is not None
            result = backend.match_uids(TABLE, everyone, node)
            assert result.complete, result
            found[query] = sorted(result.ranks)
        return found

    before = answers()
    assert all(before.values())
    assert backend.unindexed_rows(TABLE) > 0
    # Low thresholds: every step runs, compaction included.
    policy = MaintenancePolicy(
        retention_seconds=300, merge_segments_above=0, compact_fragments_above=1
    )
    report = backend.maintain(TABLE, policy)
    assert [step.name for step in report.steps if step.ran] == [
        "index",
        "merge",
        "compact",
        "cleanup",
    ]
    assert backend.unindexed_rows(TABLE) == 0
    assert answers() == before
