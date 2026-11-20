"""Maintenance of a real table (spec 03 5.2)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.embedded.test_embedded import TABLE
from tests.embedded.test_embedded import record
from tests.embedded.test_embedded import write
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.indexing.versions import BODY_CONTRACT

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
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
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
            result = backend.match_uids(TABLE, everyone, node, current=EVERY_UID)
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


def _dataset(backend: EmbeddedBackend) -> Any:
    handle = backend._handle(TABLE)
    handle.checkout_latest()
    return handle.to_lance()


def _write_batches(backend: EmbeddedBackend, count: int, start: int = 0) -> None:
    for batch in range(start, start + count):
        write(backend, *(record(f"u{batch:02d}-{n}", 1) for n in range(3)))


NO_MERGE_NO_COMPACT = {"merge_segments_above": 1000, "compact_fragments_above": 1000}


def test_compact_step_reduces_fragments(backend: EmbeddedBackend) -> None:
    _write_batches(backend, 6)
    before = len(_dataset(backend).get_fragments())
    policy = MaintenancePolicy(retention_seconds=300, compact_fragments_above=2)
    report = backend.maintain(TABLE, policy)
    assert {s.name: s.ran for s in report.steps}["compact"]
    assert len(_dataset(backend).get_fragments()) < before
    assert backend.count_rows(TABLE) == 18


def test_merge_step_reduces_segments(backend: EmbeddedBackend) -> None:
    from collective.lancedb.backend.maintenance import _segments

    # Each index step adds a segment for the rows written since the last.
    for round_ in range(4):
        _write_batches(backend, 1, start=round_)
        backend.maintain(
            TABLE, MaintenancePolicy(retention_seconds=300, **NO_MERGE_NO_COMPACT)
        )
    before = _segments(_dataset(backend))
    assert max(before.values()) > 2
    policy = MaintenancePolicy(
        retention_seconds=300,
        merge_segments_above=2,
        merge_segments=8,
        compact_fragments_above=1000,
    )
    report = backend.maintain(TABLE, policy)
    assert {s.name: s.ran for s in report.steps}["merge"]
    after = _segments(_dataset(backend))
    assert all(after[name] < count for name, count in before.items() if count > 2)


def test_each_step_sees_the_previous_step(backend: EmbeddedBackend) -> None:
    _write_batches(backend, 4)
    policy = MaintenancePolicy(
        retention_seconds=300, merge_segments_above=0, compact_fragments_above=1
    )
    report = backend.maintain(TABLE, policy)
    assert all(step.ran and step.error is None for step in report.steps)
    # The report and the handle are at the version the last step made, and
    # compaction kept the rows the index step had just indexed.
    assert report.version_after == _dataset(backend).version
    assert report.version_after == backend.version(TABLE)
    assert report.unindexed_before > 0 and report.unindexed_after == 0


def test_failed_step_does_not_stop_later_steps(
    backend: EmbeddedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    _write_batches(backend, 4)
    optimizer = sys.modules["lance.dataset"].DatasetOptimizer

    def broken(self: Any, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the index step failed")

    monkeypatch.setattr(optimizer, "optimize_indices", broken)
    policy = MaintenancePolicy(
        retention_seconds=300, merge_segments_above=0, compact_fragments_above=1
    )
    report = backend.maintain(TABLE, policy)
    steps = {step.name: step for step in report.steps}
    assert steps["index"].error == "RuntimeError"
    assert steps["compact"].ran and steps["compact"].error is None
    assert steps["cleanup"].ran and steps["cleanup"].error is None
    assert not report.interrupted


@pytest.mark.parametrize("allowed", [1, 2, 3, 4])
def test_cached_handle_sees_maintenance(backend: EmbeddedBackend, allowed: int) -> None:
    _write_batches(backend, 4)
    asked = 0

    def should_continue() -> bool:
        nonlocal asked
        asked += 1
        return asked <= allowed

    policy = MaintenancePolicy(
        retention_seconds=300, merge_segments_above=1000, compact_fragments_above=1
    )
    report = backend.maintain(TABLE, policy, should_continue=should_continue)
    # After as many steps as were allowed, the cached read handle is at the
    # version the last of them made.
    assert backend.version(TABLE) == report.version_after
    assert report.version_after == _dataset(backend).version


def test_should_continue_is_asked_before_every_step(backend: EmbeddedBackend) -> None:
    _write_batches(backend, 4)
    asked: list[int] = []

    def should_continue() -> bool:
        asked.append(len(asked))
        return True

    policy = MaintenancePolicy(
        retention_seconds=300, merge_segments_above=1000, compact_fragments_above=1
    )
    report = backend.maintain(TABLE, policy, should_continue=should_continue)
    assert [step.name for step in report.steps] == [
        "index",
        "merge",
        "compact",
        "cleanup",
    ]
    assert len(asked) == 4  # once before each step (merge had nothing to merge)
