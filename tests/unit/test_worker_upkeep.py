"""The worker around long backend steps: creating a table and maintenance
run inside the lease keepalive, and stop when the lease is lost or the
keepalive gives up."""

from __future__ import annotations

import threading
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping
from tests.unit.test_worker import T0
from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings

TTL = 0.3
# How long to wait at most for the keepalive thread to act: it acts every
# TTL / 3, but a loaded machine may run it late.
KEEPALIVE_DEADLINE = 10.0
SHORT = WorkerSettings(lease_ttl=TTL, write_margin=0.09, keepalive_max_seconds=5)


class SlowBackend(FakeBackend):
    """Runs a callback in the middle of ``ensure_table`` and of the first
    maintenance step, as a long native call would let time pass."""

    def __init__(self) -> None:
        super().__init__()
        self.during_ensure: Callable[[], None] | None = None
        self.during_step: Callable[[], None] | None = None
        self.applied = 0
        self.during_scan: Callable[[], None] | None = None
        self.scans = 0
        self.steps_asked = 0
        self.version_before_maintain: int | None = None

    def ensure_table(self, table: TableName) -> Any:
        if self.during_ensure is not None:
            self.during_ensure()
        return super().ensure_table(table)

    def find_duplicate_uids(self, table: TableName, *, limit: int) -> Any:
        self.scans += 1
        if self.during_scan is not None:
            self.during_scan()
        return super().find_duplicate_uids(table, limit=limit)

    def apply(self, table: TableName, batch: Any) -> Any:
        self.applied += 1
        return super().apply(table, batch)

    def maintain(self, table: TableName, policy: Any, *, should_continue: Any = None):  # type: ignore[no-untyped-def]
        self.version_before_maintain = self.version(table)

        def asked() -> bool:
            self.steps_asked += 1
            if self.steps_asked == 2 and self.during_step is not None:
                # The first step ran; time passes before the second.
                self.during_step()
            return should_continue is None or bool(should_continue())

        return super().maintain(table, policy, should_continue=asked)


def take_lease(world: World, owner: str = "another-process") -> None:  # noqa: F811
    manager = transaction.TransactionManager()
    connection = world.db.open(transaction_manager=manager)
    connection.root()[lease.LEASE_KEY] = PersistentMapping(
        {"owner": owner, "until": T0 + 500, "acquired_at": T0}
    )
    manager.commit()
    connection.close()


#: The keepalives the worker opened in the running test.
KEEPS: list[lease.KeepAlive] = []


@pytest.fixture(autouse=True)
def recorded_keepalives(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    opened = lease.lease_keepalive

    @contextmanager
    def recording(*args: Any, **kwargs: Any) -> Iterator[lease.KeepAlive]:
        with opened(*args, **kwargs) as keep:
            KEEPS.append(keep)
            yield keep

    KEEPS.clear()
    monkeypatch.setattr(lease, "lease_keepalive", recording)
    yield
    KEEPS.clear()


def wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = threading.Event()
    timer = threading.Timer(KEEPALIVE_DEADLINE, deadline.set)
    timer.start()
    try:
        while not condition():
            assert not deadline.wait(0.01), f"the keepalive did not {what}"
    finally:
        timer.cancel()


def wait_lost() -> None:
    wait_for(lambda: KEEPS[-1].lost, "see the lease go")


def wait_exceeded() -> None:
    wait_for(lambda: KEEPS[-1].exceeded, "give up")


def wait_extended(world: World) -> None:  # noqa: F811
    """Until the keepalive extended the lease past the test's clock."""

    def extended() -> bool:
        connection = world.db.open()
        try:
            return bool(connection.root()[lease.LEASE_KEY]["until"] > world.clock())
        finally:
            connection.close()

    wait_for(extended, "extend the lease")


@pytest.fixture
def slow(world: World) -> SlowBackend:  # noqa: F811
    backend = SlowBackend()
    world.backend = backend
    return backend


def worker_of(world: World, **kwargs: Any) -> IndexWorker:  # noqa: F811
    return world.worker(worker_settings=SHORT, **kwargs)


# -- ensure_table ------------------------------------------------


def test_no_apply_after_lease_lost_during_ensure_table(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)

    def lose() -> None:
        take_lease(world)
        wait_lost()

    slow.during_ensure = lose
    worker.tick()
    assert slow.applied == 0
    assert world.read("/a")["outbox"].stats().pending == 1
    assert not worker.status().holds_lease
    # The job is still there: once the lease is free again, it is written.
    lease.release(world.db, "another-process")
    slow.during_ensure = None
    worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_no_apply_after_keepalive_exceeded_during_ensure_table(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)

    def stuck() -> None:
        world.clock.now += SHORT.keepalive_max_seconds + 1
        wait_exceeded()

    slow.during_ensure = stuck
    worker.tick()
    assert slow.applied == 0
    assert worker.status().keepalive_exceeded == 1
    assert world.read("/a")["outbox"].stats().pending == 1


def test_apply_runs_after_ensure_table_when_lease_was_extended(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)

    def long_but_kept() -> None:
        world.clock.now += 1  # longer than the lease, shorter than the limit
        wait_extended(world)

    slow.during_ensure = long_but_kept
    worker.tick()
    assert slow.applied == 1
    assert set(world.rows("/a", "u1")) == {"u1"}
    assert worker.status().keepalive_exceeded == 0


# -- maintenance ---------------------------------------------


def due_now(world: World, slow: SlowBackend) -> tuple[IndexWorker, TableName]:  # noqa: F811
    world.save("/a", "u1")
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1))
    worker = worker_of(world, upkeep=upkeep)
    worker.tick()  # creates the table and seeds the count
    world.save("/a", "u2")
    slow.steps_asked = 0
    return worker, documents_table_name("/a")


def test_lost_lease_stops_remaining_steps(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, table = due_now(world, slow)

    def lose() -> None:
        take_lease(world)
        wait_lost()

    slow.during_step = lose
    worker.tick()
    # Asked before step 2 and answered no: steps 3 and 4 were not asked.
    assert slow.steps_asked == 2
    assert worker.upkeep.due(table, now=world.clock())
    # The index step ran, but its version is not published.
    assert slow.version(table) != slow.version_before_maintain
    assert world.read("/a")["state"].published().version == (
        slow.version_before_maintain
    )
    assert not worker.status().holds_lease


def stuck_once(world: World, slow: SlowBackend) -> None:  # noqa: F811
    """The first maintenance step outlives the keepalive's limit."""

    def stuck() -> None:
        slow.during_step = None
        world.clock.now += SHORT.keepalive_max_seconds + 1
        wait_exceeded()

    slow.during_step = stuck


def test_exceeded_stops_remaining_steps_and_publishes_nothing(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    # Once the lease is no longer extended, this process may not hold it:
    # nothing is published, and the rest of the tick waits.
    worker, table = due_now(world, slow)
    world.save("/b", "u9")
    stuck_once(world, slow)
    worker.tick()
    assert slow.steps_asked == 2
    assert worker.status().keepalive_exceeded == 1
    # The tick's write is published; nothing of maintenance is.
    before = slow.version_before_maintain
    assert world.read("/a")["state"].published().version == before
    assert slow.version(table) != before  # the index step did run
    assert worker.upkeep.due(table, now=world.clock())
    assert world.rows("/b", "u9") == {}
    # The lease is not taken for held: the next tick takes it again.
    assert not worker.status().holds_lease


def test_all_steps_run_while_lease_is_extended(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, table = due_now(world, slow)

    def long_but_kept() -> None:
        world.clock.now += 1
        wait_extended(world)

    slow.during_step = long_but_kept
    worker.tick()
    assert slow.steps_asked == 4
    assert not worker.upkeep.due(table, now=world.clock())
    assert worker.status().keepalive_exceeded == 0
    assert worker.status().holds_lease


# -- the duplicate scan after a takeover ----------------------------------


def test_duplicate_scan_runs_inside_keepalive(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    lease.acquire(world.db, "earlier-process", now=T0 - 120, ttl=60)  # expired
    world.save("/a", "u1")
    worker = worker_of(world)
    worker.tick()  # takes the expired lease over; the scan waits 2 TTL

    def lose() -> None:
        take_lease(world)
        wait_lost()

    slow.during_scan = lose
    for _ in range(3):
        world.clock.now += TTL
        worker.tick()
        if slow.scans:
            break
    assert slow.scans == 1
    # The keepalive saw the lease go: the worker stops writing.
    assert not worker.status().holds_lease


def test_stop_request_ends_maintenance_between_steps(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, table = due_now(world, slow)
    slow.during_step = worker.request_stop  # SIGTERM during the first step
    worker.tick()
    assert slow.steps_asked == 2  # asked before step 2, answered no
    assert worker.upkeep.due(table, now=world.clock())
    # The done step is published; the lease is still held until the loop
    # gives it back.
    assert world.read("/a")["state"].published().version == slow.version(table)
    assert worker.status().holds_lease


def conflict_on_first_scan(slow: SlowBackend) -> None:
    from ZODB.POSException import ConflictError

    def conflict() -> None:
        if slow.scans == 1:
            raise ConflictError("another transaction changed the outbox")

    slow.during_scan = conflict


def scan_after_takeover(world: World, worker: IndexWorker) -> None:  # noqa: F811
    lease.acquire(world.db, "earlier-process", now=T0 - 120, ttl=60)  # expired
    worker.tick()  # takes the expired lease over; the scan waits 2 TTL
    world.clock.now += 2 * TTL + 0.01


def test_duplicate_scan_after_takeover_retries_a_conflicted_site(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker = worker_of(world)
    scan_after_takeover(world, worker)
    conflict_on_first_scan(slow)
    worker.tick()
    assert slow.scans == 2  # /a conflicted, /b was scanned
    assert worker.status().conflicts == 1
    worker.tick()
    assert slow.scans == 3  # /a again, /b not
    worker.tick()
    assert slow.scans == 3  # the scan after the takeover is done


def test_duplicate_scan_after_lost_lease_resumes_with_the_remaining_sites(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker = worker_of(world)
    scan_after_takeover(world, worker)

    def lose() -> None:
        if slow.scans == 1:
            take_lease(world)
            wait_lost()

    slow.during_scan = lose
    worker.tick()
    assert slow.scans == 1 and not worker.status().holds_lease
    lease.release(world.db, "another-process")
    worker.tick()
    assert slow.scans == 3  # /a and /b, neither was scanned to the end
    worker.tick()
    assert slow.scans == 3


def test_requested_duplicate_scan_retries_a_conflicted_site(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)
    worker.tick()
    with world.edit() as sites:
        sites["/a"]["requests"] = ("scan_duplicates",)
    conflict_on_first_scan(slow)
    worker.tick()
    assert slow.scans == 1 and worker.status().last_duplicate_scan is None
    worker.tick()
    assert slow.scans == 2 and worker.status().last_duplicate_scan is not None
    worker.tick()
    assert slow.scans == 2


def test_failed_duplicate_scan_is_not_retried_and_other_sites_are_scanned(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker = worker_of(world)
    scan_after_takeover(world, worker)

    def fail() -> None:
        if slow.scans == 1:
            raise RuntimeError("the scan failed")

    slow.during_scan = fail
    worker.tick()
    assert slow.scans == 2
    assert worker.status().last_error == "RuntimeError"
    worker.tick()
    assert slow.scans == 2


# -- one table per tick --------------------------------------------


class CountingBackend(FakeBackend):
    def __init__(self) -> None:
        super().__init__()
        self.maintained: list[TableName] = []
        self.exists_asked: list[TableName] = []

    def maintain(self, table: TableName, policy: Any, *, should_continue: Any = None):  # type: ignore[no-untyped-def]
        self.maintained.append(table)
        return super().maintain(table, policy, should_continue=should_continue)

    def table_exists(self, table: TableName) -> bool:
        self.exists_asked.append(table)
        return super().table_exists(table)


@pytest.fixture
def counting(world: World) -> CountingBackend:  # noqa: F811
    backend = CountingBackend()
    world.backend = backend
    return backend


def test_one_table_per_tick(
    world: World,  # noqa: F811
    counting: CountingBackend,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=60))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker.tick()  # creates both tables; nothing is due yet
    assert counting.maintained == []
    world.clock.now += 61  # both tables are due now
    worker.tick()
    assert counting.maintained == [documents_table_name("/a")]
    worker.tick()
    assert counting.maintained == [
        documents_table_name("/a"),
        documents_table_name("/b"),
    ]
    worker.tick()
    assert len(counting.maintained) == 2


# -- a site without a table ----------------------------------------------------------


def test_idle_tick_remembers_a_missing_table_for_a_while(
    world: World,  # noqa: F811
    counting: CountingBackend,
) -> None:
    from collective.lancedb.indexing.worker import TABLE_ABSENT_RECHECK

    table = documents_table_name("/b")  # /b has no document, so no table
    worker = world.worker()
    worker.tick()
    assert counting.exists_asked.count(table) == 1
    worker.tick()
    world.clock.now += TABLE_ABSENT_RECHECK - 0.1
    worker.tick()
    assert counting.exists_asked.count(table) == 1
    world.clock.now += 0.2
    worker.tick()
    assert counting.exists_asked.count(table) == 2


def test_filter_updates_count_as_written_rows(
    world: World,  # noqa: F811
    counting: CountingBackend,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=2, optimize_max_age=3600))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()  # one row: not due
    assert counting.maintained == []
    with world.edit() as sites:
        sites["/a"]["outbox"].add("u1", "security_update", now=int(world.clock() * 1e6))
    worker.tick()  # an ACL-only change is a written row too
    assert counting.maintained == [documents_table_name("/a")]


def test_idle_ticks_do_not_commit_the_lease_every_time(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acquired: list[float] = []
    acquire = lease.acquire

    def counting_acquire(*args: Any, **kwargs: Any) -> Any:
        acquired.append(kwargs["now"])
        return acquire(*args, **kwargs)

    monkeypatch.setattr(lease, "acquire", counting_acquire)
    worker = world.worker()  # lease_ttl 60
    worker.tick()
    assert len(acquired) == 1
    last = world.db.lastTransaction()
    for _ in range(3):
        world.clock.now += 5  # well inside the lease
        worker.tick()
    assert len(acquired) == 1
    assert world.db.lastTransaction() == last  # idle ticks wrote nothing
    world.clock.now += 10  # a third of the lease used: extended
    worker.tick()
    assert len(acquired) == 2


def test_maintenance_runs_only_with_lease(
    world: World,  # noqa: F811
    counting: CountingBackend,
) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=60))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()  # one unindexed row: not due yet
    assert counting.maintained == []
    worker.stop()  # the lease is given back
    take_lease(world)  # and another process holds it
    world.clock.now += 61  # due by age now
    worker.tick()
    assert counting.maintained == []
    assert worker.upkeep.due(documents_table_name("/a"), now=world.clock())


# -- a table whose maintenance keeps being interrupted ------------------------------


class InterruptingBackend(CountingBackend):
    """Every maintenance of the given tables stops before its first step,
    as when a large table outlasts the lease's keepalive every time."""

    def __init__(self, stuck: set[TableName]) -> None:
        super().__init__()
        self.stuck = stuck

    def maintain(self, table: TableName, policy: Any, *, should_continue: Any = None):  # type: ignore[no-untyped-def]
        if table in self.stuck:
            should_continue = lambda: False  # noqa: E731
        return super().maintain(table, policy, should_continue=should_continue)


def due_everywhere(world: World, backend: CountingBackend) -> IndexWorker:  # noqa: F811
    world.backend = backend
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=60))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker.tick()  # creates both tables; nothing is due yet
    world.clock.now += 61  # both tables are due now
    return worker


def test_an_interrupted_table_does_not_keep_the_slot_from_the_next_site(
    world: World,  # noqa: F811
) -> None:
    # The tables that are due take the one slot in turn;
    # an interrupted table stays due but goes behind the others.
    stuck = documents_table_name("/a")
    backend = InterruptingBackend({stuck})
    worker = due_everywhere(world, backend)
    for _ in range(3):
        worker.tick()
    assert documents_table_name("/b") in backend.maintained
    # The interrupted table is still tried again, not dropped.
    assert backend.maintained.count(stuck) >= 2


def test_two_interrupted_tables_do_not_starve_a_third(
    world: World,  # noqa: F811
) -> None:
    from collective.lancedb.backend.schema import chunks_table_name

    chunks = chunks_table_name("/a")
    stuck = {documents_table_name("/a"), chunks}
    backend = InterruptingBackend(stuck)
    backend.ensure_chunks_table(chunks, 4)
    with world.edit() as sites:
        sites["/a"]["derived"] = (chunks,)
    worker = due_everywhere(world, backend)
    worker.upkeep.request(chunks)  # due until a maintenance finishes
    # Three tables are due: each is tried within three ticks of the others.
    for _ in range(4):
        worker.tick()
    assert documents_table_name("/b") in backend.maintained
    assert chunks in backend.maintained


def test_an_early_site_due_every_tick_does_not_starve_a_later_site(
    world: World,  # noqa: F811
) -> None:
    # A review's trace: an early site keeps its documents and chunks tables
    # due in every tick (each maintenance finishes, the next writes make
    # it due again); a later site's table is due too.
    from collective.lancedb.backend.schema import chunks_table_name

    chunks = chunks_table_name("/a")
    backend = CountingBackend()
    backend.ensure_chunks_table(chunks, 4)
    with world.edit() as sites:
        sites["/a"]["derived"] = (chunks,)
    worker = due_everywhere(world, backend)
    later = documents_table_name("/b")
    for _ in range(3):
        worker.upkeep.request(documents_table_name("/a"))
        worker.upkeep.request(chunks)
        worker.tick()
    assert later in backend.maintained


def test_a_waiting_table_no_longer_due_does_not_hold_back_the_next(
    world: World,  # noqa: F811
) -> None:
    # /a waited for the slot, then was maintained some other way and is no
    # longer due: /b, seen after it in the same tick, need not leave the
    # slot to it.
    from collective.lancedb.backend.records import MaintenancePolicy

    backend = CountingBackend()
    worker = due_everywhere(world, backend)
    first, later = documents_table_name("/a"), documents_table_name("/b")
    worker.tick()  # /a takes the slot, /b waits
    worker.upkeep.request(first)
    worker.tick()  # /b, never tried, takes it; /a waits
    report = backend.maintain(first, MaintenancePolicy(retention_seconds=900))
    worker.upkeep.done(first, report, now=world.clock())
    worker.upkeep.request(later)
    backend.maintained.clear()
    worker.tick()
    assert backend.maintained == [later]


# -- after a keepalive that gave up: the next tick, under the lease ------------


@pytest.fixture
def recoveries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sites checked as after taking the lease."""
    from collective.lancedb.indexing import recovery

    seen: list[str] = []
    original = recovery.on_acquire

    def on_acquire(session: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(session.site_id)
        return original(session, *args, **kwargs)

    monkeypatch.setattr(recovery, "on_acquire", on_acquire)
    return seen


def test_maintenance_runs_again_and_publishes_in_the_next_tick(
    world: World,  # noqa: F811
    slow: SlowBackend,
    recoveries: list[str],
) -> None:
    worker, table = due_now(world, slow)
    stuck_once(world, slow)
    worker.tick()
    recoveries.clear()
    world.clock.now += 1
    worker.tick()
    # Taken again as after a start: every site checked before it is written.
    assert recoveries == ["/a", "/b"]
    assert world.read("/a")["state"].published().version == slow.version(table)
    assert not worker.upkeep.due(table, now=world.clock())
    assert worker.status().holds_lease


def test_nothing_is_written_while_another_writer_holds_the_lease(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, _ = due_now(world, slow)
    stuck_once(world, slow)
    worker.tick()
    published = world.read("/a")["state"].published().version
    # Meanwhile the lease ran out and another process took it.
    take_lease(world)
    world.save("/a", "u3")
    applied = slow.applied
    world.clock.now += 1
    worker.tick()
    assert slow.applied == applied
    assert world.read("/a")["state"].published().version == published
    assert not worker.status().holds_lease


def test_an_exceeded_duplicate_scan_requeues_nothing_and_runs_again(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker = worker_of(world)
    scan_after_takeover(world, worker)

    def stuck() -> None:
        if slow.scans == 1:
            world.clock.now += SHORT.keepalive_max_seconds + 1
            wait_exceeded()

    slow.during_scan = stuck
    worker.tick()
    assert slow.scans == 1
    assert worker.status().keepalive_exceeded == 1
    # Not recorded: the scan did not commit.
    assert worker.status().last_duplicate_scan is None
    world.clock.now += 1
    worker.tick()
    assert slow.scans == 3  # /a and /b, read again under the lease
    assert worker.status().last_duplicate_scan is not None


def test_a_tick_stopped_after_its_commit_scans_nothing(
    world: World,  # noqa: F811
    slow: SlowBackend,
    recoveries: list[str],
) -> None:
    from collective.lancedb.indexing.worker import AfterCommitResult

    world.save("/a", "u1")
    worker = worker_of(world)
    scan_after_takeover(world, worker)
    gave_up = [False]

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> Any:
        if session.site_id == "/a" and not gave_up[0]:
            gave_up[0] = True
            with kwargs["keepalive"]() as keep:
                keep._exceeded.set()
        return AfterCommitResult()

    world.sites.after = after
    worker.tick()
    # The tick stopped after the site's work: its scan waits.
    assert slow.scans == 0
    recoveries.clear()
    world.clock.now += 1
    worker.tick()
    # Taken again as after a start: checked before written, then scanned.
    assert recoveries == ["/a", "/b"]
    assert slow.scans == 1  # /a; /b has no table yet


def test_a_table_made_while_the_keepalive_gave_up_is_checked_again(
    world: World,  # noqa: F811
    slow: SlowBackend,
    recoveries: list[str],
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)

    def stuck() -> None:
        slow.during_ensure = None
        world.clock.now += SHORT.keepalive_max_seconds + 1
        wait_exceeded()

    slow.during_ensure = stuck
    worker.tick()
    assert worker.status().keepalive_exceeded == 1
    recoveries.clear()
    world.clock.now += 1
    worker.tick()
    assert "/a" in recoveries
    assert set(world.rows("/a", "u1")) == {"u1"}


# -- a step that fails after its keepalive gave up ------------------------------


def exceed_then_fail(world: World, error: str) -> Callable[[], None]:  # noqa: F811
    def run() -> None:
        world.clock.now += SHORT.keepalive_max_seconds + 1
        wait_exceeded()
        raise RuntimeError(error)

    return run


def test_maintenance_that_fails_after_giving_up_publishes_nothing(
    world: World,  # noqa: F811
    slow: SlowBackend,
    recoveries: list[str],
) -> None:
    worker, table = due_now(world, slow)
    world.save("/b", "u9")
    once = exceed_then_fail(world, "after the limit")

    def step() -> None:
        slow.during_step = None
        once()

    slow.during_step = step
    worker.tick()
    assert worker.status().keepalive_exceeded == 1
    assert world.read("/a")["state"].published().version == slow.version_before_maintain
    assert world.rows("/b", "u9") == {}
    assert not worker.status().holds_lease
    recoveries.clear()
    world.clock.now += 1
    worker.tick()
    assert recoveries == ["/a", "/b"]
    assert world.read("/a")["state"].published().version == slow.version(table)


def test_a_table_made_that_fails_after_giving_up_stops_the_tick(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    worker = worker_of(world)
    once = exceed_then_fail(world, "after the limit")

    def ensure() -> None:
        slow.during_ensure = None
        once()

    slow.during_ensure = ensure
    worker.tick()
    assert worker.status().keepalive_exceeded == 1
    assert world.rows("/b", "u2") == {}
    assert not worker.status().holds_lease


def duplicated(slow: SlowBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan finds u1 duplicated in every site that has a table."""
    from collective.lancedb.backend.records import DuplicateReport

    def find(table: TableName, *, limit: int) -> Any:
        slow.scans += 1
        if slow.during_scan is not None:
            slow.during_scan()
        return DuplicateReport(uids=("u1",), truncated=False, scanned_rows=2)

    monkeypatch.setattr(slow, "find_duplicate_uids", find)


def requeued(world: World, site: str) -> int:  # noqa: F811
    return int(world.read(site)["outbox"].stats().pending)


def test_a_scan_that_fails_after_giving_up_keeps_the_site_for_later(
    world: World,  # noqa: F811
    slow: SlowBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u1")
    worker = worker_of(world)
    scan_after_takeover(world, worker)
    duplicated(slow, monkeypatch)
    failing = exceed_then_fail(world, "a read error after the limit")

    def scan() -> None:
        if slow.scans == 1:
            failing()

    slow.during_scan = scan
    worker.tick()
    # Neither site's duplicates were requeued: /a failed after giving up,
    # and /b was not scanned in that tick.
    assert slow.scans == 1
    assert requeued(world, "/a") == requeued(world, "/b") == 0
    assert worker.status().keepalive_exceeded == 1
    world.clock.now += 1
    worker.tick()
    # Both, under the lease taken again.
    assert slow.scans == 3
    assert requeued(world, "/a") == requeued(world, "/b") == 1


def test_a_scan_that_only_fails_is_not_tried_again(
    world: World,  # noqa: F811
    slow: SlowBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.save("/a", "u1")
    world.save("/b", "u1")
    worker = worker_of(world)
    scan_after_takeover(world, worker)
    duplicated(slow, monkeypatch)

    def scan() -> None:
        if slow.scans == 1:
            raise RuntimeError("a read error")

    slow.during_scan = scan
    worker.tick()
    assert slow.scans == 2  # /a failed, /b went on
    assert requeued(world, "/b") == 1 and requeued(world, "/a") == 0
    assert worker.status().holds_lease


# -- two actions in one after_commit -----------------------------------------------


def two_actions(world: World, ran: list[str], *, give_up: bool) -> Any:  # noqa: F811
    from collective.lancedb.indexing.worker import AfterCommitResult

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> Any:
        if session.site_id != "/a" or ran:
            return AfterCommitResult()
        for name in ("first", "second", "third"):
            # The first two check the lease and then keep it alive, as
            # drop_unused and vector_index do; the third keeps it alive
            # without asking first, as embedding does.
            if name != "third" and not kwargs["lease_ok"]():
                ran.append(f"{name}:not_run")
                continue
            with kwargs["keepalive"]() as keep:
                if not keep.may_continue():
                    ran.append(f"{name}:stopped")
                    continue
                ran.append(name)
                if give_up and name == "first":
                    world.clock.now += SHORT.keepalive_max_seconds + 1
                    wait_exceeded()
        return AfterCommitResult(did=True)

    return after


def test_an_action_after_one_that_gave_up_does_not_start(
    world: World,  # noqa: F811
    slow: SlowBackend,
    recoveries: list[str],
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)
    worker.tick()
    ran: list[str] = []
    world.sites.after = two_actions(world, ran, give_up=True)
    world.save("/a", "u2")
    acquired = len([k for k in KEEPS])
    worker.tick()
    assert ran == ["first", "second:not_run", "third:stopped"]
    # No keepalive was opened after the first: the lease was not extended
    # again in this tick.
    assert len(KEEPS) == acquired + 1
    assert not worker.status().holds_lease
    recoveries.clear()
    world.clock.now += 1
    worker.tick()
    assert "/a" in recoveries


def test_two_actions_both_run_while_the_lease_is_kept(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)
    worker.tick()
    ran: list[str] = []
    world.sites.after = two_actions(world, ran, give_up=False)
    world.save("/a", "u2")
    worker.tick()
    assert ran == ["first", "second", "third"]
    assert worker.status().holds_lease
