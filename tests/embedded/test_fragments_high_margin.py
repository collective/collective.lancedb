"""When the status page warns about fragments (spec 08 8.1), on LanceDB.

Maintenance joins the small fragments only: a table built with one large
batch keeps that fragment, and a few single writes leave [large, small]
after maintenance. The next maintenance comes after optimize_writes
writes, so a table whose maintenance works holds up to 2 + optimize_writes
fragments just before it: no warning then. Only when maintenance was
missed does the count go above the warning's threshold.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.embedded.test_embedded import TABLE
from tests.embedded.test_embedded import record
from tests.embedded.test_embedded import write

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.maintenance.status import fragments_high

pytestmark = pytest.mark.lancedb

#: A fragment of compact_target_rows rows or more is not rewritten. The
#: worker's target is 100,000 rows; a lower one here gives the same shape
#: with a faster test.
LARGE = 2_000
POLICY = MaintenancePolicy(
    retention_seconds=900, compact_fragments_above=1, compact_target_rows=LARGE
)


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[EmbeddedBackend]:
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_table(TABLE)
    yield backend
    backend.close()


def single_writes(backend: EmbeddedBackend, start: int, count: int) -> None:
    for number in range(start, start + count):
        write(backend, record(f"w{number:05d}", 1))


def maintained_with_a_large_fragment(backend: EmbeddedBackend) -> int:
    """The review's table: one large batch, three single writes, the
    worker's maintenance (it compacts whenever more than one is left)."""
    write(backend, *(record(f"b{number:05d}", 1) for number in range(LARGE)))
    single_writes(backend, 0, 3)
    report = backend.maintain(TABLE, POLICY)
    assert not report.interrupted
    left = backend.fragment_count(TABLE)
    assert left == 2  # the large fragment is not rewritten
    return left


POLICY_DEFAULT_TARGET = MaintenancePolicy(retention_seconds=900).compact_target_rows

#: optimize_writes scaled down for the writes on LanceDB; the threshold is
#: a function of it, and the default's numbers are checked below.
WRITES = 10


def test_working_maintenance_does_not_warn_before_its_next_trigger(
    backend: EmbeddedBackend,
) -> None:
    writes = WRITES
    left = maintained_with_a_large_fragment(backend)
    # One write short of the next trigger: 2 + (writes - 1) fragments.
    single_writes(backend, 3, writes - 1)
    count = backend.fragment_count(TABLE)
    assert count == left + writes - 1
    assert count > writes  # the old threshold warned here
    assert not fragments_high(
        count, optimize_writes=writes, rows=backend.count_rows(TABLE), target_rows=LARGE
    )


def test_maintenance_that_stopped_is_warned_about(backend: EmbeddedBackend) -> None:
    writes = WRITES
    left = maintained_with_a_large_fragment(backend)
    # Two whole rounds of writes pass with no maintenance.
    single_writes(backend, 3, 2 * writes)
    count = backend.fragment_count(TABLE)
    assert count == left + 2 * writes
    assert fragments_high(
        count, optimize_writes=writes, rows=backend.count_rows(TABLE), target_rows=LARGE
    )


def test_the_default_trigger_warns_only_after_a_missed_maintenance() -> None:
    writes = UpkeepSettings().optimize_writes  # 150
    target = POLICY_DEFAULT_TARGET
    # A table of one large fragment (under 100,000 rows of it): two left by
    # a maintenance, 149 writes: 151, no warning.
    assert not fragments_high(
        2 + writes - 1, optimize_writes=writes, rows=50_000, target_rows=target
    )
    # A trigger passed with no maintenance: above twice the trigger.
    assert fragments_high(
        2 + 2 * writes - 1, optimize_writes=writes, rows=50_000, target_rows=target
    )


def test_a_large_table_keeps_many_fragments_after_working_maintenance(
    backend: EmbeddedBackend,
) -> None:
    """The contrast an outside review asked for: a table with many large
    fragments keeps them after a maintenance that works. Fixed at twice
    optimize_writes, the threshold would warn about it."""
    writes = WRITES
    large = 3 * writes  # more large fragments than twice the trigger
    for batch in range(large):
        write(backend, *(record(f"b{batch:03d}-{n:05d}", 1) for n in range(LARGE)))
    single_writes(backend, 0, 3)
    report = backend.maintain(TABLE, POLICY)
    assert not report.interrupted
    left = backend.fragment_count(TABLE)
    assert left > 2 * writes  # many are left, rightly
    single_writes(backend, 3, writes - 1)
    count = backend.fragment_count(TABLE)
    rows = backend.count_rows(TABLE)
    assert not fragments_high(
        count, optimize_writes=writes, rows=rows, target_rows=LARGE
    )
    # A missed trigger on the same table is still noticed.
    single_writes(backend, 3 + writes - 1, writes + 1)
    assert fragments_high(
        backend.fragment_count(TABLE),
        optimize_writes=writes,
        rows=backend.count_rows(TABLE),
        target_rows=LARGE,
    )
