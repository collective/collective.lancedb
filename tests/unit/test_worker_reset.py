"""The worker's tick around table switches (spec 02 15, Phase 3): held
writes, the reset-only tick, and the administrator's requests."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_worker import World
from tests.unit.test_worker import put_docs
from tests.unit.test_worker import request_build
from tests.unit.test_worker import world  # noqa: F401

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.outbox import Work
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.indexing.worker import RESET_TARGET_IS_PREVIOUS

TABLE = documents_table_name("/a")
NEW = TableName(f"{TABLE}_2")


class Recording(FakeBackend):
    """Counts drops and writes per table."""

    def __init__(self) -> None:
        super().__init__()
        self.dropped: list[TableName] = []
        self.applied: list[TableName] = []

    def drop_table(self, table: TableName) -> None:
        self.dropped.append(table)
        if self.table_exists(table):
            super().drop_table(table)

    def apply(self, table: TableName, batch: Any) -> Any:
        self.applied.append(table)
        return super().apply(table, batch)


@pytest.fixture
def backend(world: World) -> Recording:  # noqa: F811
    recording = Recording()
    world.backend = recording
    return recording


def mark(world: World, **values: Any) -> None:  # noqa: F811
    with world.edit() as sites:
        for key, value in values.items():
            sites["/a"][key] = value


def site(world: World) -> Any:  # noqa: F811
    return world.read("/a")


def a_calls(world: World) -> list[str]:  # noqa: F811
    return list(world.sites.calls)


# -- writes held ---------------------------------------------------------------


def test_held_site_claims_nothing_and_keeps_jobs(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, held="rebuild")
    worker = world.worker()
    worker.tick()
    assert backend.applied == []
    assert site(world)["outbox"].stats().pending == 1
    mark(world, held=None)  # the switch is done
    worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_held_site_does_not_call_begin_tick(world: World) -> None:  # noqa: F811
    mark(world, held="rebuild")
    world.sites.calls.clear()
    worker = world.worker()
    worker.tick()
    # /b is not held: one call; /a none.
    assert a_calls(world).count("begin_tick") == 1


# -- the reset-only tick ---------------------------------------------------------


def test_table_reset_runs_before_claim_and_after_writes_held(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True)
    worker = world.worker()
    worker.tick()  # the reset tick
    assert backend.dropped == [TABLE]
    assert backend.table_exists(TABLE)
    assert site(world)["fresh_pending"] is False
    assert backend.applied == []  # no document in the reset tick
    assert site(world)["outbox"].stats().pending == 1
    worker.tick()  # the work comes in the next tick
    assert backend.applied == [TABLE]
    assert backend.dropped == [TABLE]


def test_table_reset_runs_even_while_writes_are_held(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    mark(world, fresh_pending=True, held="rebuild")
    world.worker().tick()
    assert backend.dropped == [TABLE]
    assert site(world)["fresh_pending"] is False


def test_reset_tick_claims_nothing_and_writes_no_documents(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    put_docs(world, "/a", 3)
    request_build(world, "/a")
    world.save("/a", "u1")
    mark(world, fresh_pending=True)
    claimed: list[str] = []
    world.sites.hook = lambda work: claimed.append(work.uid)
    world.worker().tick()
    assert claimed == []
    assert backend.applied == []
    assert site(world)["outbox"].build_progress().done == 0


def test_reset_only_tick_does_not_call_begin_tick(world: World) -> None:  # noqa: F811
    mark(world, fresh_pending=True)
    world.sites.calls.clear()
    world.worker().tick()
    assert a_calls(world).count("begin_tick") == 1  # /b only


def test_reset_tick_does_not_take_requests(world: World) -> None:  # noqa: F811
    mark(world, fresh_pending=True, requests=("optimize",))
    worker = world.worker()
    world.sites.calls.clear()
    worker.tick()
    assert site(world)["requests"] == ("optimize",)  # still asked
    worker.tick()
    assert site(world)["requests"] == ()
    assert ("optimize", True, "scheduled") in site(world)["results"]


def test_reset_only_tick_does_not_sweep_or_flush(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing.outbox import Outbox

    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()  # a done record whose keys a sweep would remove
    mark(world, fresh_pending=True)
    sweeps: list[str] = []
    original_sweep, original_flush = Outbox.sweep, Outbox.flush_build_retries

    def sweep(self: Outbox, **kwargs: Any) -> Any:
        sweeps.append("sweep")
        return original_sweep(self, **kwargs)

    def flush(self: Outbox, **kwargs: Any) -> Any:
        sweeps.append("flush")
        return original_flush(self, **kwargs)

    monkeypatch.setattr(Outbox, "sweep", sweep)
    monkeypatch.setattr(Outbox, "flush_build_retries", flush)
    world.sites.fail.add("/b")  # only /a ticks
    worker.tick()
    assert sweeps == []


def test_table_reset_never_drops_the_previous_table(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True, previous=TABLE)  # a broken record
    worker = world.worker()
    worker.tick()
    assert backend.dropped == []
    assert worker.status().site_blocked == {"/a": RESET_TARGET_IS_PREVIOUS}
    assert backend.applied == []
    assert site(world)["fresh_pending"] is True


def test_table_reset_proceeds_when_there_is_no_previous_table(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    mark(world, fresh_pending=True, previous=None)
    worker = world.worker()
    worker.tick()
    assert backend.dropped == [TABLE]
    assert worker.status().site_blocked == {}


def test_reset_target_block_is_rechecked_every_tick_and_clears_after_a_good_reset_commit(  # noqa: E501
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True, previous=TABLE)
    worker = world.worker()
    worker.tick()
    world.sites.calls.clear()
    worker.tick()  # still the same record: checked again, still blocked
    assert a_calls(world).count("previous_table") == 1
    assert worker.status().site_blocked == {"/a": RESET_TARGET_IS_PREVIOUS}
    # The administrator restarts the build: a new table number.
    mark(world, table=NEW, previous=None)
    worker.tick()
    assert backend.dropped == [NEW]
    assert worker.status().site_blocked == {}
    worker.tick()
    assert backend.applied == [NEW]


def test_reset_target_block_stays_when_the_reset_commit_fails(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    mark(world, fresh_pending=True, previous=TABLE)
    worker = world.worker()
    worker.tick()
    mark(world, table=NEW, previous=None)

    def collide() -> None:
        world.sites.on_previous = None
        mark(world, requests=("optimize",))  # changes the site's mapping

    world.sites.on_previous = collide
    worker.tick()  # the reset's commit conflicts
    assert worker.status().conflicts == 1
    assert worker.status().site_blocked == {"/a": RESET_TARGET_IS_PREVIOUS}
    assert site(world)["fresh_pending"] is True
    worker.tick()
    assert worker.status().site_blocked == {}


def test_previous_table_is_read_in_the_reset_tick_not_cached(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    mark(world, fresh_pending=True, previous=TABLE)
    worker = world.worker()
    worker.tick()
    assert backend.dropped == []
    mark(world, previous=None)  # repaired in the record, same table
    worker.tick()
    assert backend.dropped == [TABLE]


def test_aborted_reset_commit_repeats_the_reset(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True)

    def collide() -> None:
        world.sites.on_previous = None
        mark(world, requests=("optimize",))

    world.sites.on_previous = collide
    worker = world.worker()
    worker.tick()
    assert worker.status().conflicts == 1
    assert site(world)["fresh_pending"] is True
    worker.tick()  # the reset again
    assert backend.dropped == [TABLE, TABLE]
    assert backend.applied == []
    worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_aborted_work_tick_after_reset_does_not_drop_the_table(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True)
    worker = world.worker()
    worker.tick()  # reset committed
    generation = site(world)["outbox"].claim(10, now=10**18)[0].generation

    def conflict_once(work: Work) -> None:
        world.sites.hook = None
        with world.edit() as sites:
            sites["/a"]["state"].bump_epoch()

    world.sites.hook = conflict_once
    worker.tick()  # written to LanceDB, then the commit conflicts
    assert worker.status().conflicts == 1
    assert backend.dropped == [TABLE]
    assert set(world.rows("/a", "u1")) == {"u1"}  # the row stays
    worker.tick()
    assert backend.dropped == [TABLE]
    assert world.rows("/a", "u1")["u1"].generation == generation
    assert site(world)["outbox"].stats().pending == 0


def test_restart_between_reset_and_work_waits_for_the_new_table(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True)
    worker = world.worker()
    worker.tick()  # reset of the first table committed
    mark(world, table=NEW, fresh_pending=True)  # another build_restart
    worker.tick()
    assert backend.dropped == [TABLE, NEW]
    assert backend.applied == []  # nothing to the old target
    worker.tick()
    assert backend.applied == [NEW]


def test_work_tick_rereads_table_and_build_record(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    mark(world, table=NEW)  # switched between two ticks
    world.save("/a", "u2")
    worker.tick()
    assert backend.applied == [TABLE, NEW]


# -- the administrator's requests -----------------------------------------------


def test_requests_are_taken_at_tick_start(world: World) -> None:  # noqa: F811
    world.save("/a", "u1")
    mark(world, requests=("optimize",))
    order: list[str] = []
    world.sites.begin = lambda session, now_us: order.append("begin_tick")
    world.sites.hook = lambda work: order.append("build_op")
    world.sites.fail.add("/b")
    world.sites.calls.clear()
    world.worker().tick()
    calls = a_calls(world)
    assert calls.index("begin_tick") < calls.index("take_requests")
    assert order == ["begin_tick", "build_op"]
    assert site(world)["requests"] == ()


def test_optimize_request_makes_maintenance_due(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=3600))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    assert backend.unindexed_rows(TABLE) > 0
    mark(world, requests=("optimize",))
    worker.tick()
    assert backend.unindexed_rows(TABLE) == 0
    assert not upkeep.due(TABLE, now=world.clock())


def test_scan_duplicates_request_runs_a_scan(world: World) -> None:  # noqa: F811
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    assert worker.status().last_duplicate_scan is None
    mark(world, requests=("scan_duplicates",))
    worker.tick()
    scan = worker.status().last_duplicate_scan
    assert scan is not None and scan.table == TABLE
    assert ("scan_duplicates", True, "scheduled") in site(world)["results"]


def test_request_of_a_later_version_is_recorded_not_run(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    mark(world, requests=("drop_unused",))
    worker.tick()
    assert backend.dropped == []
    assert ("drop_unused", False, "not_in_this_version") in site(world)["results"]
