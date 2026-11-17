from __future__ import annotations

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings

TABLE = TableName("documents__t")
T0 = 1_800_000_000.0


def report(unindexed_after: int) -> MaintenanceReport:
    return MaintenanceReport(
        table=TABLE,
        version_before=1,
        version_after=2,
        unindexed_before=10,
        unindexed_after=unindexed_after,
        versions_removed=0,
        steps=(),
    )


def test_due_after_enough_rows() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=100))
    schedule.note_written(TABLE, 60, now=T0)
    assert not schedule.due(TABLE, now=T0)
    schedule.note_written(TABLE, 40, now=T0 + 1)
    assert schedule.due(TABLE, now=T0 + 1)


def test_due_after_max_age_with_few_rows() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=100, optimize_max_age=60))
    schedule.note_written(TABLE, 1, now=T0)
    assert not schedule.due(TABLE, now=T0 + 59)
    assert schedule.due(TABLE, now=T0 + 60)


def test_seed_keeps_the_reason_after_a_restart() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=100))
    assert not schedule.seeded(TABLE)
    schedule.seed(TABLE, 150, now=T0)
    assert schedule.seeded(TABLE)
    assert schedule.due(TABLE, now=T0)
    schedule.seed(TABLE, 0, now=T0)  # seeding twice changes nothing
    assert schedule.due(TABLE, now=T0)


def test_done_counts_what_is_left() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=100, optimize_max_age=60))
    schedule.note_written(TABLE, 500, now=T0)
    schedule.done(TABLE, report(0), now=T0 + 1)
    assert not schedule.due(TABLE, now=T0 + 3600)
    schedule.done(TABLE, report(5), now=T0 + 2)
    assert schedule.due(TABLE, now=T0 + 62)


def test_nothing_written_is_never_due() -> None:
    schedule = UpkeepSchedule()
    schedule.note_written(TABLE, 0, now=T0)
    assert not schedule.due(TABLE, now=T0 + 10**6)
