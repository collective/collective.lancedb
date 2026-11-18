"""The worker's ``after_apply`` hook (spec 02 section 15, Phase 4).

The hook runs in the tick's transaction right after a successful
``apply``, before the work is completed. Its own failures do not stop the
keyword writes, except a ConflictError, which aborts the tick like any
other conflict. Before it runs the lease is checked again; when too little
is left the tick is aborted rather than committed without the hook.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping
from tests.unit.test_worker import T0
from tests.unit.test_worker import World
from tests.unit.test_worker import put_docs
from tests.unit.test_worker import request_build
from tests.unit.test_worker import world  # noqa: F401
from ZODB.POSException import ConflictError

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.worker import WorkerSettings


def record_calls(world: World) -> list[tuple[Any, Any]]:  # noqa: F811
    seen: list[tuple[Any, Any]] = []

    def on_apply(session: Any, backend: Any, batch: Any, result: Any) -> None:
        seen.append((batch, result))

    world.sites.on_apply = on_apply
    return seen


def pending(world: World) -> int:  # noqa: F811
    count: int = world.read("/a")["outbox"].stats().pending
    return count


def test_after_apply_gets_the_batch_and_result(world: World) -> None:  # noqa: F811
    seen = record_calls(world)
    world.save("/a", "u1")
    world.worker().tick()
    ((batch, result),) = seen
    assert [record.uid for record in batch.upserts] == ["u1"]
    assert result.rows_written == 1


def test_after_apply_runs_for_build_page_rows(world: World) -> None:  # noqa: F811
    seen = record_calls(world)
    uids = put_docs(world, "/a", 3)
    request_build(world, "/a")
    worker = world.worker()
    while worker.tick():
        pass
    written = {record.uid for batch, _ in seen for record in batch.upserts}
    assert written == set(uids)


class Refusing(FakeBackend):
    def apply(self, table: Any, batch: Any) -> Any:
        from collective.lancedb.backend.errors import BackendError

        raise BackendError("write failed")


def test_after_apply_not_called_when_apply_fails(world: World) -> None:  # noqa: F811
    seen = record_calls(world)
    world.backend = Refusing()
    world.save("/a", "u1")
    world.worker().tick()
    assert seen == []
    assert pending(world) == 1


def test_conflict_in_after_apply_aborts_the_tick_and_keeps_the_jobs(
    world: World,  # noqa: F811
) -> None:
    raised: list[str] = []

    def conflict_once(session: Any, backend: Any, batch: Any, result: Any) -> None:
        if not raised:
            raised.append("once")
            raise ConflictError("chunks state")

    world.sites.on_apply = conflict_once
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    status = worker.status()
    assert status.conflicts == 1
    assert pending(world) == 1
    assert world.read("/a")["state"].published() is None
    worker.tick()
    assert pending(world) == 0
    assert world.read("/a")["state"].published() is not None


def test_other_error_in_after_apply_keeps_keyword_writes(
    world: World,  # noqa: F811
) -> None:
    def broken(session: Any, backend: Any, batch: Any, result: Any) -> None:
        raise ValueError("a bug in the hook")

    world.sites.on_apply = broken
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}
    assert pending(world) == 0
    assert world.read("/a")["state"].published() is not None
    assert worker.status().last_error == "ValueError"
    assert worker.status().conflicts == 0


def test_failed_after_apply_is_undone_and_reported_to_the_session(
    world: World,  # noqa: F811
) -> None:
    # What the hook wrote before it failed is not committed half-done; the
    # session is told instead, to have the chunks checked again.
    def half_then_broken(session: Any, backend: Any, batch: Any, result: Any) -> None:
        session.site["half"] = True
        raise ValueError("a bug in the hook")

    world.sites.on_apply = half_then_broken
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    site = world.read("/a")
    assert "half" not in site
    # The session hears which batch failed, to keep what it owed.
    assert site["apply_failed"] == (("ValueError", ("u1",)),)
    assert site["outbox"].stats().pending == 0  # the keyword write went on
    assert site["state"].published() is not None


def test_failure_of_after_apply_failed_aborts_the_tick(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Nothing took over what the batch owed: the work is not completed,
    # and the next tick writes it again and calls the hook again (spec 02
    # r1.36 15 (c)). Seen in last_error and the log.
    from tests.unit.test_worker import Session

    def broken(session: Any, backend: Any, batch: Any, result: Any) -> None:
        raise ValueError("a bug in the hook")

    reports: list[str] = []

    def report_broken(self: Any, error: BaseException, batch: Any, result: Any) -> None:
        reports.append(type(error).__name__)
        if len(reports) == 1:
            raise KeyError("cannot record")

    monkeypatch.setattr(Session, "after_apply_failed", report_broken)
    world.sites.on_apply = broken
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    assert pending(world) == 1
    assert world.read("/a")["state"].published() is None
    assert worker.status().last_error == "KeyError"
    assert any("after_apply_failed" in r.message for r in caplog.records)
    # The next tick: the same batch again, and this time it is recorded.
    worker.tick()
    assert pending(world) == 0
    assert reports == ["ValueError", "ValueError"]


def test_conflict_from_after_apply_failed_aborts_the_tick(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_worker import Session

    def broken(session: Any, backend: Any, batch: Any, result: Any) -> None:
        raise ValueError("a bug in the hook")

    def report_conflict(
        self: Any, error: BaseException, batch: Any, result: Any
    ) -> None:
        raise ConflictError("chunks state")

    monkeypatch.setattr(Session, "after_apply_failed", report_conflict)
    world.sites.on_apply = broken
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    assert pending(world) == 1
    assert worker.status().conflicts == 1


class LeaseLostDuringApply(FakeBackend):
    """The write succeeds, and meanwhile another process took the lease."""

    def __init__(self, world: World) -> None:  # noqa: F811
        super().__init__()
        self.world = world
        self.armed = False

    def apply(self, table: Any, batch: Any) -> Any:
        result = super().apply(table, batch)
        if self.armed:
            self.armed = False
            self.world.clock.now = T0 + 45  # less than the write margin left
            manager = transaction.TransactionManager()
            connection = self.world.db.open(transaction_manager=manager)
            connection.root()[lease.LEASE_KEY] = PersistentMapping(
                {"owner": "another-process", "until": T0 + 50, "acquired_at": T0}
            )
            manager.commit()
            connection.close()
        return result


def test_after_apply_waits_for_a_lease_check(world: World) -> None:  # noqa: F811
    seen = record_calls(world)
    backend = LeaseLostDuringApply(world)
    world.backend = backend
    worker = world.worker(worker_settings=WorkerSettings(lease_ttl=60, write_margin=20))
    world.save("/a", "u0")
    worker.tick()
    assert len(seen) == 1
    world.save("/a", "u1")
    generation = world.read("/a")["outbox"].claim(10, now=10**18)[0].generation
    backend.armed = True
    worker.tick()
    # The row is in LanceDB, but the hook did not run and nothing committed.
    assert world.rows("/a", "u1")["u1"].generation == generation
    assert len(seen) == 1
    assert pending(world) == 1
    # Once the other lease expired, the next tick writes the same
    # generation again and the hook runs for it.
    world.clock.now = T0 + 51
    worker.tick()
    assert pending(world) == 0
    assert [record.uid for record in seen[-1][0].upserts] == ["u1"]
    assert seen[-1][0].upserts[0].generation == generation


def test_after_apply_gets_a_batch_that_wrote_no_row(world: World) -> None:  # noqa: F811
    # An ACL-only change of a document the table has no row of: nothing is
    # written to the documents table, and the hook still hears of it.
    seen = record_calls(world)
    world.save("/a", "u0")
    worker = world.worker()
    worker.tick()  # the table exists
    with world.edit() as sites:
        sites["/a"]["docs"]["f1"] = PersistentMapping({"title": "F", "acl": ["a"]})
        sites["/a"]["outbox"].add("f1", "security_update", now=int(world.clock() * 1e6))
    worker.tick()
    batch, result = seen[-1]
    assert [update.uid for update in batch.filter_updates] == ["f1"]
    assert result.rows_written == 0


class Stop(BaseException):
    """Like KeyboardInterrupt or SystemExit: never swallowed."""


def test_base_exception_from_after_apply_is_not_swallowed(
    world: World,  # noqa: F811
) -> None:
    def stop(session: Any, backend: Any, batch: Any, result: Any) -> None:
        raise Stop()

    world.sites.on_apply = stop
    world.save("/a", "u1")
    worker = world.worker()
    with pytest.raises(Stop):
        worker.tick()
    assert pending(world) == 1
    assert world.read("/a")["state"].published() is None


def test_after_apply_runs_inside_the_tick_transaction(
    world: World,  # noqa: F811
) -> None:
    def note(session: Any, backend: Any, batch: Any, result: Any) -> None:
        session.site["noted"] = [r.uid for r in batch.upserts]

    world.sites.on_apply = note
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    site = world.read("/a")
    # Committed with the completion of the work, in one transaction.
    assert site["noted"] == ["u1"]
    assert site["outbox"].stats().pending == 0

    def note_then_conflict(session: Any, backend: Any, batch: Any, result: Any) -> None:
        session.site["noted"] = ["lost"]
        raise ConflictError("chunks state")

    world.sites.on_apply = note_then_conflict
    world.save("/a", "u2")
    worker.tick()
    site = world.read("/a")
    # Aborted with the tick: neither the hook's write nor the completion.
    assert site["noted"] == ["u1"]
    assert site["outbox"].stats().pending == 1
