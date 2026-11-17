"""The worker around long backend steps: creating a table and maintenance
run inside the lease keepalive, and stop when the lease is lost or the
keepalive gives up."""

from __future__ import annotations

import threading
from collections.abc import Callable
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
# The keepalive looks every TTL / 3; waiting a little longer lets it act.
KEEPALIVE_TURN = TTL / 3 + 0.1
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


def wait_keepalive() -> None:
    threading.Event().wait(KEEPALIVE_TURN)


@pytest.fixture
def slow(world: World) -> SlowBackend:  # noqa: F811
    backend = SlowBackend()
    world.backend = backend
    return backend


def worker_of(world: World, **kwargs: Any) -> IndexWorker:  # noqa: F811
    return world.worker(worker_settings=SHORT, **kwargs)


# -- ensure_table (spec 02, 03-F1) ------------------------------------------------


def test_no_apply_after_lease_lost_during_ensure_table(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    world.save("/a", "u1")
    worker = worker_of(world)

    def lose() -> None:
        take_lease(world)
        wait_keepalive()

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
        wait_keepalive()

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
        wait_keepalive()

    slow.during_ensure = long_but_kept
    worker.tick()
    assert slow.applied == 1
    assert set(world.rows("/a", "u1")) == {"u1"}
    assert worker.status().keepalive_exceeded == 0


# -- maintenance (spec 03 5.1, 03-F1) ---------------------------------------------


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
        wait_keepalive()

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


def test_exceeded_stops_remaining_steps_and_publishes_done_steps(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, table = due_now(world, slow)

    def stuck() -> None:
        world.clock.now += SHORT.keepalive_max_seconds + 1
        wait_keepalive()

    slow.during_step = stuck
    worker.tick()
    assert slow.steps_asked == 2
    assert worker.status().keepalive_exceeded == 1
    # The index step ran: its version is published.
    assert world.read("/a")["state"].published().version == slow.version(table)
    assert world.backend.unindexed_rows(table) == 0


def test_all_steps_run_while_lease_is_extended(
    world: World,  # noqa: F811
    slow: SlowBackend,
) -> None:
    worker, table = due_now(world, slow)

    def long_but_kept() -> None:
        world.clock.now += 1
        wait_keepalive()

    slow.during_step = long_but_kept
    worker.tick()
    assert slow.steps_asked == 4
    assert not worker.upkeep.due(table, now=world.clock())
    assert worker.status().keepalive_exceeded == 0
    assert worker.status().holds_lease


# -- the duplicate scan after a takeover (spec 02) ----------------------------------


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
        wait_keepalive()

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
