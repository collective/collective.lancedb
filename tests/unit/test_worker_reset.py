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


def test_held_site_still_commits_takes_requests_and_runs_after_commit(
    world: World,  # noqa: F811
) -> None:
    seen = given(world)
    world.save("/a", "u1")
    mark(
        world,
        held="rebuild",
        requests=("drop_unused", "optimize", "scan_duplicates", "vector_rebuild"),
    )
    world.sites.fail.add("/b")
    world.worker().tick()
    # The rebuild advances in after_commit, also while writes are held.
    assert [kwargs["requested"] for kwargs in seen] == [
        frozenset({"drop_unused", "vector_rebuild"})
    ]
    assert site(world)["requests"] == ()  # taken, and the take committed
    results = site(world)["results"]
    assert ("optimize", True, "scheduled") in results
    assert ("scan_duplicates", True, "scheduled") in results
    assert site(world)["outbox"].stats().pending == 1


def test_held_site_does_not_call_begin_tick_but_commits(
    world: World,  # noqa: F811
) -> None:
    def edit(session: Any, now_us: int) -> None:
        raise AssertionError("begin_tick is not called while writes are held")

    mark(world, held="rebuild", requests=("optimize",))
    world.sites.begin = edit
    world.worker().tick()
    assert ("optimize", True, "scheduled") in site(world)["results"]


def test_scan_duplicates_runs_on_held_site(world: World) -> None:  # noqa: F811
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    mark(world, held="columns", requests=("scan_duplicates",))
    worker.tick()
    scan = worker.status().last_duplicate_scan
    assert scan is not None and scan.table == TABLE


def test_held_site_is_swept(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing.outbox import Outbox

    swept: list[Any] = []
    sweep = Outbox.sweep

    def counting(self: Outbox, **kwargs: Any) -> Any:
        swept.append(kwargs["keys"])
        return sweep(self, **kwargs)

    monkeypatch.setattr(Outbox, "sweep", counting)
    mark(world, held="rebuild")
    world.sites.fail.add("/b")
    world.worker().tick()
    assert swept == [None]  # a step of the round, as on a tick without work


def test_held_site_moves_build_retries_to_jobs(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ZODB.POSException import ConflictError

    from collective.lancedb.indexing.outbox import Outbox

    put_docs(world, "/a", 3)
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = True
    request_build(world, "/a")
    add = Outbox.add
    failures = [1]

    def add_once_fails(self: Outbox, *args: Any, **kwargs: Any) -> Any:
        if failures:
            failures.pop()
            raise ConflictError("the sweep collides")
        return add(self, *args, **kwargs)

    monkeypatch.setattr(Outbox, "add", add_once_fails)
    worker = world.worker()
    worker.tick()  # d001 cannot be read, and the flush of it collides
    monkeypatch.setattr(Outbox, "add", add)
    assert site(world)["outbox"].build_retries_pending()
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = False
    mark(world, held="rebuild")
    worker.tick()
    # Moved to an ordinary job by the sweep, which waits for the switch.
    outbox = site(world)["outbox"]
    assert not outbox.build_retries_pending()
    assert outbox.stats().pending == 1
    assert world.rows("/a", "d001") == {}
    mark(world, held=None)
    worker.tick()
    assert set(world.rows("/a", "d001")) == {"d001"}


def test_optimize_request_on_held_site_is_scheduled_and_runs_after_release(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=3600))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    mark(world, held="schema", requests=("optimize",))
    worker.tick()
    assert ("optimize", True, "scheduled") in site(world)["results"]
    assert backend.unindexed_rows(TABLE) > 0  # asked for, kept for later
    mark(world, held=None)
    worker.tick()
    assert backend.unindexed_rows(TABLE) == 0


def test_no_maintenance_of_active_table_while_held(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=2, optimize_max_age=60))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()  # one row: not due yet
    assert backend.unindexed_rows(TABLE) > 0
    mark(world, held="rebuild")
    world.save("/a", "u2")
    world.clock.now += 61  # due by rows and by age alike
    worker.tick()
    worker.tick()
    assert backend.unindexed_rows(TABLE) > 0
    assert site(world)["outbox"].stats().pending == 1


def test_optimize_after_switch_targets_the_new_active_table(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=3600))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    mark(world, held="rebuild", requests=("optimize",))
    worker.tick()
    mark(world, held=None, table=NEW)  # the rebuild switched to its table
    world.save("/a", "u2")
    worker.tick()
    assert backend.unindexed_rows(NEW) == 0  # the request went to the new table
    assert backend.unindexed_rows(TABLE) > 0  # the old one is not maintained
    world.save("/a", "u3")
    worker.tick()
    assert backend.unindexed_rows(TABLE) > 0
    assert backend.unindexed_rows(NEW) > 0  # one request, one maintenance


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


def test_table_reset_waits_when_little_of_the_lease_is_left(
    world: World,  # noqa: F811
    backend: Recording,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_worker import Session
    from tests.unit.test_worker_upkeep import take_lease

    worker = world.worker()
    worker.tick()  # holds the lease
    mark(world, fresh_pending=True)
    needs_reset = Session.table_needs_reset

    def late(self: Session) -> bool:
        # The lease runs short and another process takes it over.
        world.clock.now += worker.worker_settings.lease_ttl - 1
        take_lease(world)
        return needs_reset(self)

    monkeypatch.setattr(Session, "table_needs_reset", late)
    worker.tick()
    assert backend.dropped == []
    assert site(world)["fresh_pending"] is True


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


def test_restart_before_the_reset_commit_resets_the_new_target(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    world.save("/a", "u1")
    mark(world, fresh_pending=True)
    worker = world.worker()
    restarted: list[bool] = []
    drop = backend.drop_table

    def restart_meanwhile(table: TableName) -> None:
        drop(table)
        if not restarted:
            # Another build_restart commits before the reset tick does.
            restarted.append(True)
            mark(world, table=NEW, fresh_pending=True)

    backend.drop_table = restart_meanwhile  # type: ignore[method-assign]
    worker.tick()  # the reset of the old target fails to commit
    assert site(world)["table"] == NEW and site(world)["fresh_pending"] is True
    worker.tick()  # the new target is reset
    assert backend.dropped == [TABLE, NEW]
    assert backend.applied == []
    worker.tick()
    assert backend.applied == [NEW]  # never a row to the old target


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


def test_vector_rebuild_is_passed_to_after_commit_as_requested(
    world: World,  # noqa: F811
) -> None:
    # Run and recorded by the session (spec 09 6.4): the tick writes no
    # result for it.
    seen = given(world)
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    mark(world, requests=("vector_rebuild",))
    world.sites.fail.add("/b")
    seen.clear()
    worker.tick()
    assert [kwargs["requested"] for kwargs in seen] == [frozenset({"vector_rebuild"})]
    assert not any(r[0] == "vector_rebuild" for r in site(world).get("results", ()))


def test_unknown_request_is_recorded_and_dropped(world: World) -> None:  # noqa: F811
    worker = world.worker()
    mark(world, requests=("from_a_newer_screen",))
    worker.tick()
    assert ("from_a_newer_screen", False, "unknown_action") in site(world)["results"]
    assert site(world)["requests"] == ()


def test_result_details_match_the_requests_module() -> None:
    from collective.lancedb.indexing import worker
    from collective.lancedb.maintenance import requests

    assert (worker.SCHEDULED, worker.NOT_IN_THIS_VERSION, worker.UNKNOWN_ACTION) == (
        requests.SCHEDULED,
        requests.NOT_IN_THIS_VERSION,
        requests.UNKNOWN_ACTION,
    )


# -- after_commit and the requests it runs (spec 02 15) -------------------------


def given(world: World) -> list[dict[str, Any]]:  # noqa: F811
    """Record what each after_commit got; return False (no work)."""
    seen: list[dict[str, Any]] = []

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        seen.append(kwargs)
        return False

    world.sites.after = after
    return seen


def test_after_commit_runs_in_a_transaction_owned_by_the_worker(
    world: World,  # noqa: F811
) -> None:
    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        session.site["advanced"] = True  # no commit here
        return False

    world.sites.after = after
    world.save("/a", "u1")
    world.worker().tick()
    assert site(world)["advanced"] is True  # committed by the worker


def test_after_commit_runs_only_with_lease(world: World) -> None:  # noqa: F811
    from collective.lancedb.indexing import lease

    lease.acquire(world.db, "another-process", now=world.clock(), ttl=60)
    world.worker().tick()
    assert "after_commit" not in world.sites.calls


def test_after_commit_true_skips_the_wait(world: World) -> None:  # noqa: F811
    world.sites.after = lambda session, backend, state, **kwargs: True
    worker = world.worker()
    worker.tick()  # takes the lease
    assert worker.tick() is True  # no work, but after_commit did some


def test_drop_unused_is_passed_to_after_commit_as_requested(
    world: World,  # noqa: F811
) -> None:
    seen = given(world)
    mark(world, requests=("drop_unused", "optimize"))
    world.sites.fail.add("/b")
    world.worker().tick()
    assert [kwargs["requested"] for kwargs in seen] == [frozenset({"drop_unused"})]


def test_tick_does_not_record_result_for_after_commit_requests(
    world: World,  # noqa: F811
) -> None:
    given(world)  # an after_commit that records nothing
    mark(world, requests=("drop_unused",))
    world.worker().tick()
    assert "drop_unused" not in {r[0] for r in site(world).get("results", ())}
    assert site(world)["requests"] == ()


def test_requested_is_not_passed_when_the_tick_aborts(
    world: World,  # noqa: F811
) -> None:
    seen = given(world)
    world.save("/a", "u1")
    mark(world, requests=("drop_unused",))

    def conflict_once(work: Work) -> None:
        world.sites.hook = None
        with world.edit() as sites:
            sites["/a"]["state"].bump_epoch()

    world.sites.hook = conflict_once
    world.sites.fail.add("/b")
    worker = world.worker()
    worker.tick()  # the tick conflicts: the request is back in the ZODB
    assert seen == []
    assert site(world)["requests"] == ("drop_unused",)
    worker.tick()
    assert [kwargs["requested"] for kwargs in seen] == [frozenset({"drop_unused"})]


def test_lost_lease_before_after_commit_records_interrupted(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = given(world)
    mark(world, requests=("drop_unused",))
    world.sites.fail.add("/b")
    worker = world.worker()
    original = worker._sweep

    def sweep_then_lose(*args: Any) -> None:
        original(*args)
        worker._lease = None  # as if lost between the commit and after_commit

    monkeypatch.setattr(worker, "_sweep", sweep_then_lose)
    worker.tick()
    assert seen == []
    assert ("drop_unused", False, "interrupted") in site(world)["results"]


def test_stop_before_after_commit_records_interrupted(
    world: World,  # noqa: F811
) -> None:
    seen = given(world)
    world.save("/a", "u1")
    mark(world, requests=("drop_unused",))
    world.sites.fail.add("/b")
    worker = world.worker()
    world.sites.hook = lambda work: worker.request_stop()  # SIGTERM mid-tick
    worker.tick()
    assert seen == []
    assert set(world.rows("/a", "u1")) == {"u1"}  # the tick itself finished
    assert ("drop_unused", False, "interrupted") in site(world)["results"]


def test_conflict_in_after_commit_is_aborted_by_the_worker_and_returns_false(
    world: World,  # noqa: F811
) -> None:
    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        session.site["advanced"] = True
        mark(world, requests=("optimize",))  # another transaction, same object
        return True

    world.sites.after = after
    world.sites.fail.add("/b")
    worker = world.worker()
    assert worker.tick() is False
    assert worker.status().after_commit_conflicts == 1
    assert worker.status().conflicts == 0  # the tick's own count
    assert "advanced" not in site(world)


def conflicting_results(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    times: int,
) -> list[int]:
    """The first ``times`` writes of an interrupted result meet another
    transaction; returns the attempts made."""
    from tests.unit.test_worker import Session

    attempts: list[int] = []
    record = Session.record_result

    def meeting(self: Session, action: str, *, ok: bool, detail: str) -> None:
        if detail == "interrupted":
            attempts.append(len(attempts) + 1)
            if len(attempts) <= times:
                mark(world, edited=len(attempts))
        record(self, action, ok=ok, detail=detail)

    monkeypatch.setattr(Session, "record_result", meeting)
    return attempts


def stop_before_after_commit(world: World) -> None:  # noqa: F811
    given(world)
    world.save("/a", "u1")
    mark(world, requests=("drop_unused",))
    world.sites.fail.add("/b")
    worker = world.worker()
    world.sites.hook = lambda work: worker.request_stop()
    worker.tick()


def test_interrupted_result_is_written_again_after_conflicts(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = conflicting_results(world, monkeypatch, times=2)
    stop_before_after_commit(world)
    assert attempts == [1, 2, 3]
    assert ("drop_unused", False, "interrupted") in site(world)["results"]


def test_interrupted_result_is_given_up_after_three_conflicts(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = conflicting_results(world, monkeypatch, times=3)
    stop_before_after_commit(world)
    assert attempts == [1, 2, 3]
    assert "results" not in site(world)  # the status shows what it showed
    warnings = [r for r in caplog.records if "requests not run" in r.getMessage()]
    assert len(warnings) == 1


def test_conflict_in_after_commit_records_interrupted_for_requested(
    world: World,  # noqa: F811
) -> None:
    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        session.record_result("drop_unused", ok=True, detail="done")
        mark(world, held=None)  # another transaction changes the site
        return True

    world.sites.after = after
    world.sites.fail.add("/b")
    mark(world, requests=("drop_unused",))
    world.worker().tick()
    results = site(world)["results"]
    assert ("drop_unused", True, "done") not in results  # aborted with it
    assert ("drop_unused", False, "interrupted") in results


def test_error_in_after_commit_records_its_type_for_requested(
    world: World,  # noqa: F811
) -> None:
    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        session.record_result("drop_unused", ok=True, detail="done")
        raise ValueError("a message that may hold paths")

    world.sites.after = after
    mark(world, requests=("drop_unused",))
    worker = world.worker()
    worker.tick()
    results = site(world)["results"]
    assert ("drop_unused", True, "done") not in results  # aborted with it
    assert ("drop_unused", False, "ValueError") in results
    assert site(world)["requests"] == ()
    assert worker.status().last_error == "ValueError"


def test_drop_then_failed_commit_leaves_tables_dropped_and_result_interrupted(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    old = TableName(f"{TABLE}__t9")
    backend.ensure_table(old)

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        backend.drop_table(old)  # LanceDB: not undone by an abort
        session.record_result("drop_unused", ok=True, detail="done")
        mark(world, held=None)
        return True

    world.sites.after = after
    world.sites.fail.add("/b")
    mark(world, requests=("drop_unused",))
    world.worker().tick()
    assert not backend.table_exists(old)
    assert ("drop_unused", False, "interrupted") in site(world)["results"]


def test_no_write_after_after_commit_lost_the_lease(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    import threading

    from tests.unit.test_worker_upkeep import take_lease

    from collective.lancedb.indexing.worker import WorkerSettings

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        if session.site_id != "/a":
            return False
        with kwargs["keepalive"]() as keep:
            take_lease(world)  # another process takes the lease meanwhile
            threading.Event().wait(0.25)  # the keepalive notices
            assert not keep.may_continue()
        return False

    worker = world.worker(
        worker_settings=WorkerSettings(lease_ttl=0.3, write_margin=0.09)
    )
    world.save("/b", "b0")
    worker.tick()  # /b's table exists: its next write needs no new table
    backend.applied.clear()
    world.sites.after = after
    world.save("/b", "b1")
    worker.tick()
    assert not worker.status().holds_lease
    assert backend.applied == []  # /b, after /a, is not written
    assert "b1" not in world.rows("/b", "b1")


def test_upkeep_settings_are_read_every_tick(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    assert backend.unindexed_rows(TABLE) > 0  # 1 row < 1000
    mark(world, upkeep=UpkeepSettings(optimize_rows=1))
    world.save("/a", "u2")
    worker.tick()  # the saved setting is read in this tick
    assert backend.unindexed_rows(TABLE) == 0


def test_held_site_does_not_advance_build_cursor(
    world: World,  # noqa: F811
    backend: Recording,
) -> None:
    uids = put_docs(world, "/a", 3)
    request_build(world, "/a")
    mark(world, held="rebuild")
    worker = world.worker()
    for _ in range(3):
        worker.tick()
    outbox = site(world)["outbox"]
    progress = outbox.build_progress()
    assert progress is not None and progress.done == 0
    assert outbox.build_cursor() is None
    assert backend.applied == []
    mark(world, held=None)  # the switch is done
    for _ in range(3):
        worker.tick()
    assert site(world)["outbox"].build_progress() is None
    assert set(world.rows("/a", *uids)) == set(uids)
