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


# -- the number of writes (spec 03 r1.9 5.1) ----------------------------------------


def test_default_number_of_writes_is_150() -> None:
    assert UpkeepSettings().optimize_writes == 150


def test_due_after_enough_writes_of_one_row() -> None:
    # One row at a time: far from optimize_rows, but each write left a
    # small fragment.
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=3600))
    for number in range(149):
        schedule.note_written(TABLE, 1, now=T0 + number)
    assert not schedule.due(TABLE, now=T0 + 149)
    schedule.note_written(TABLE, 1, now=T0 + 149)
    assert schedule.due(TABLE, now=T0 + 149)


def test_a_write_of_no_row_is_not_counted() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_writes=2))
    schedule.note_written(TABLE, 1, now=T0)
    schedule.note_written(TABLE, 0, now=T0)
    assert not schedule.due(TABLE, now=T0)


def test_maintenance_starts_the_writes_again() -> None:
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_writes=3))
    for _ in range(3):
        schedule.note_written(TABLE, 1, now=T0)
    assert schedule.due(TABLE, now=T0)
    schedule.done(TABLE, report(0), now=T0)
    schedule.note_written(TABLE, 1, now=T0)
    assert not schedule.due(TABLE, now=T0)


def test_seed_takes_the_writes_from_the_fragments() -> None:
    # After a start the schedule knows nothing: the table's fragments tell
    # how many writes waited for maintenance.
    schedule = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_writes=150))
    schedule.seed(TABLE, 0, now=T0, fragments=151)
    assert schedule.due(TABLE, now=T0)
    other = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_writes=150))
    other.seed(TABLE, 0, now=T0, fragments=150)
    assert not other.due(TABLE, now=T0)
