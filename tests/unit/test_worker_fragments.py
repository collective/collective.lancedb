"""Maintenance by the number of writes, and the derived tables' writes made
in after_apply (spec 03 r1.9 5.1, spec 02 r1.39 15)."""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401
from tests.unit.test_worker_upkeep import CountingBackend
from tests.unit.test_worker_upkeep import counting  # noqa: F401

from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings

CHUNKS = chunks_table_name("/a")


def schedule(writes: int) -> UpkeepSchedule:
    return UpkeepSchedule(
        UpkeepSettings(
            optimize_rows=1000, optimize_max_age=3600, optimize_writes=writes
        )
    )


def acl_update(world: World, uid: str) -> None:  # noqa: F811
    with world.edit() as sites:
        sites["/a"]["outbox"].add(uid, "security_update", now=int(world.clock() * 1e6))


def test_acl_updates_one_at_a_time_reach_maintenance_by_writes(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    upkeep = schedule(5)
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()  # the table is made and counted from its fragments
    counting.maintained.clear()
    for _ in range(4):
        acl_update(world, "u1")
        worker.tick()
    assert counting.maintained == []  # 5 rows: far from optimize_rows
    acl_update(world, "u1")
    worker.tick()
    assert counting.maintained == [documents_table_name("/a")]


def chunk_writes(rows: int) -> Any:
    def on_apply(session: Any, backend: Any, batch: Any, result: Any) -> Any:
        return {CHUNKS: rows} if session.site_id == "/a" else {}

    return on_apply


def test_rows_after_apply_wrote_reach_maintenance(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    counting.ensure_chunks_table(CHUNKS, 4)
    upkeep = schedule(3)
    upkeep.seed(CHUNKS, 0, now=world.clock(), fragments=1)
    world.sites.on_apply = chunk_writes(1)
    worker = world.worker(upkeep=upkeep)
    for number in range(3):
        world.save("/a", f"u{number}")
        worker.tick()
    assert CHUNKS in counting.maintained


def test_rows_of_an_aborted_tick_are_not_counted(world: World) -> None:  # noqa: F811
    upkeep = schedule(1)
    upkeep.seed(CHUNKS, 0, now=world.clock(), fragments=1)
    world.backend.ensure_chunks_table(CHUNKS, 4)

    def write_then_conflict(session: Any, backend: Any, batch: Any, result: Any) -> Any:
        if session.site_id != "/a":
            return {}
        # Another transaction changes what the tick will commit.
        with world.edit() as sites:
            sites["/a"]["state"].bump_epoch()
        return {CHUNKS: 1}

    world.sites.on_apply = write_then_conflict
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    assert worker.status().conflicts == 1
    assert not upkeep.due(CHUNKS, now=world.clock())


def test_rows_of_an_aborted_tick_are_not_counted_with_the_next_one(
    world: World,  # noqa: F811
) -> None:
    upkeep = schedule(1)
    upkeep.seed(CHUNKS, 0, now=world.clock(), fragments=1)
    world.backend.ensure_chunks_table(CHUNKS, 4)
    aborted: list[bool] = []

    def first_aborts(session: Any, backend: Any, batch: Any, result: Any) -> Any:
        if session.site_id != "/a":
            return {}
        if not aborted:
            aborted.append(True)
            with world.edit() as sites:
                sites["/a"]["state"].bump_epoch()
            return {CHUNKS: 1}
        return {}  # the next tick writes nothing to the chunks

    world.sites.on_apply = first_aborts
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    assert worker.status().conflicts == 1
    worker.tick()  # commits; its after_apply wrote no chunk row
    assert world.read("/a")["outbox"].stats().pending == 0
    assert not upkeep.due(CHUNKS, now=world.clock())


def test_a_new_worker_takes_the_writes_from_the_fragments(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    # Fragments left by single writes, nothing unindexed: after a restart
    # only the fragments tell that the table is due.
    from tests.unit.test_worker import T0

    from collective.lancedb.backend.records import DocumentRecord
    from collective.lancedb.backend.records import FilterColumns
    from collective.lancedb.backend.records import MaintenancePolicy
    from collective.lancedb.backend.records import WriteBatch

    table = documents_table_name("/a")
    counting.ensure_table(table)
    for number in range(6):
        record = DocumentRecord(
            "/a",
            f"u{number}",
            f"{number:016x}",
            "T",
            None,
            "B",
            FilterColumns(("a",), None, None),
        )
        counting.apply(table, WriteBatch(upserts=(record,), indexed_at=world_now(T0)))
    counting.maintain(table, MaintenancePolicy(retention_seconds=900))
    assert counting.unindexed_rows(table) == 0
    assert counting.fragment_count(table) == 6
    counting.maintained.clear()
    worker = world.worker(upkeep=schedule(5))
    worker.tick()
    assert table in counting.maintained


def world_now(seconds: float) -> Any:
    from datetime import UTC
    from datetime import datetime

    return datetime.fromtimestamp(seconds, UTC)


def mark(world: World, **values: Any) -> None:  # noqa: F811
    with world.edit() as sites:
        sites["/a"].update(values)


def test_a_derived_table_that_does_not_exist_is_skipped(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    mark(world, derived=(CHUNKS,), requests=("optimize",))
    worker = world.worker(upkeep=schedule(5))
    world.save("/a", "u1")
    for _ in range(3):
        worker.tick()
    assert worker.status().last_error is None
    assert CHUNKS not in counting.maintained


def test_a_derived_table_is_seeded_after_a_start_without_a_write(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    from collective.lancedb.backend.records import MaintenancePolicy

    counting.ensure_chunks_table(CHUNKS, 4)
    counting._tables[CHUNKS].fragments = 7
    counting.maintain(CHUNKS, MaintenancePolicy(retention_seconds=900))
    mark(world, derived=(CHUNKS,))
    worker = world.worker(upkeep=schedule(5))
    worker.tick()
    worker.tick()
    assert CHUNKS in counting.maintained


def test_a_fragment_count_that_cannot_be_read_is_retried_on_the_next_tick(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    # The site's tick fails and says so (the write is committed already);
    # the table stays unseeded, so the next tick reads it again.
    counting.ensure_chunks_table(CHUNKS, 4)
    mark(world, derived=(CHUNKS,))
    failures = [OSError("cannot read the table's statistics")]
    real = counting.fragment_count

    def fragment_count(table: Any) -> int:
        if table == CHUNKS and failures:
            raise failures.pop()
        return real(table)

    counting.fragment_count = fragment_count  # type: ignore[method-assign]
    worker = world.worker(upkeep=schedule(5))
    worker.tick()
    assert worker.status().last_error == "OSError"
    assert not worker.upkeep.seeded(CHUNKS)
    worker.tick()
    assert worker.upkeep.seeded(CHUNKS)
