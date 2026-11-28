"""The documents reconciliation.

A row can be left without the document's current version and no work
queued to fix it (an undo, a restore, a rollback, a write lost with an
aborted tick). On a period the worker reads the catalog's uids a range at
a time and queues an upsert for every document without a live row of its
current version; the ordinary worker then writes it.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
import transaction
from ZODB.POSException import ConflictError

from collective.lancedb.backend.records import KeyPage
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.versions import new_body_version
from collective.lancedb.site import site_id_of

from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def outbox(world: World) -> Any:  # noqa: F811
    transaction.begin()
    return get_outbox(world.portal)


def every_range_now(world: World, page: int = 1) -> None:  # noqa: F811
    worker = world.worker()
    worker.worker_settings = dataclasses.replace(
        worker.worker_settings, reconcile_page=page, reconcile_interval=0.0
    )


def one_pass(world: World) -> None:  # noqa: F811
    """Ticks until a whole pass has ended, then the work it queued."""
    before = outbox(world).reconcile_ended_at
    for _ in range(20):
        world.worker().tick()
        if outbox(world).reconcile_ended_at != before:
            break
    else:
        raise AssertionError("the pass did not end")
    world.drain()


def stored(world: World) -> Any:  # noqa: F811
    world.backend.refresh(world.table)
    (record,) = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    return record


def current(world: World) -> int:  # noqa: F811
    found: int = outbox(world).body_versions[world.uid]
    return found


def pending_of(world: World, uid: str) -> bool:  # noqa: F811
    return bool(outbox(world).has_pending_work(uid))


def test_a_row_of_another_version_is_written_again(
    world: World,  # noqa: F811
) -> None:
    every_range_now(world)
    stale = dataclasses.replace(stored(world), body_version=new_body_version())
    world.backend.apply(
        world.table, WriteBatch(upserts=(stale,), indexed_at=datetime.now(UTC))
    )
    assert not pending_of(world, world.uid)
    one_pass(world)
    assert stored(world).body_version == current(world)


def test_a_missing_row_is_written_again(world: World) -> None:  # noqa: F811
    every_range_now(world)
    world.backend.delete_rows(world.table, [world.uid])
    one_pass(world)
    assert stored(world).body_version == current(world)


def test_a_version_changed_without_work_is_written(world: World) -> None:  # noqa: F811
    # As an undo of an edit would leave it: the store holds another version
    # than the row, and no job was queued.
    every_range_now(world)
    transaction.begin()
    get_outbox(world.portal).body_versions[world.uid] = new_body_version()
    transaction.commit()
    one_pass(world)
    assert stored(world).body_version == current(world)


def test_work_waiting_is_left_to_that_work(world: World) -> None:  # noqa: F811
    # The row is of another version, and a job for the document waits (not
    # due before the pass): the pass leaves it to that job.
    import time

    every_range_now(world, page=50)
    stale = dataclasses.replace(stored(world), body_version=new_body_version())
    world.backend.apply(
        world.table, WriteBatch(upserts=(stale,), indexed_at=datetime.now(UTC))
    )
    transaction.begin()
    later = int((time.time() + 3600) * 1_000_000)
    get_outbox(world.portal).add(world.uid, "upsert", now=later)
    transaction.commit()
    assert pending_of(world, world.uid)
    before = outbox(world).reconcile_ended_at
    for _ in range(20):
        world.worker().tick()
        if outbox(world).reconcile_ended_at != before:
            break
    found = outbox(world)
    assert found.reconcile_ended_at != before
    assert found.reconcile_last_pass["queued"] == 0


def test_failed_body_work_is_not_queued_again(world: World) -> None:  # noqa: F811
    from .test_body_version_binding import dead_after_edit

    every_range_now(world)
    dead_after_edit(world)
    assert world.uid in outbox(world).dead_by_uid
    one_pass(world)
    # It waits for Retry failed jobs, not for every pass.
    assert not pending_of(world, world.uid)
    assert world.uid in outbox(world).dead_by_uid


def test_an_abort_reads_the_range_again(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    every_range_now(world, page=50)
    world.backend.delete_rows(world.table, [world.uid])
    from collective.lancedb.indexing.outbox import Outbox

    original = Outbox.add
    calls = []

    def conflicting(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise ConflictError()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Outbox, "add", conflicting)
    world.worker().tick()
    assert outbox(world).reconcile_cursor is None  # the range was not passed
    assert not pending_of(world, world.uid)
    monkeypatch.setattr(Outbox, "add", original)
    one_pass(world)
    assert stored(world).body_version == current(world)


def test_a_cut_read_queues_every_uid_of_its_range(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    every_range_now(world, page=50)
    original = world.backend.document_keys

    def full(*args: Any, **kwargs: Any) -> KeyPage:
        page = original(*args, **kwargs)
        return KeyPage(rows=page.rows, cut=True)

    monkeypatch.setattr(world.backend, "document_keys", full)
    world.worker().tick()
    assert pending_of(world, world.uid)
    assert pending_of(world, world.other)


def test_a_pass_waits_for_the_interval(world: World) -> None:  # noqa: F811
    every_range_now(world, page=50)
    one_pass(world)
    worker = world.worker()
    worker.worker_settings = dataclasses.replace(
        worker.worker_settings, reconcile_interval=3600.0
    )
    world.backend.delete_rows(world.table, [world.uid])
    worker.tick()
    assert not pending_of(world, world.uid)
    last = outbox(world).reconcile_last_pass
    assert last is not None and last["documents"] >= 2


def test_the_status_page_shows_the_last_pass(world: World) -> None:  # noqa: F811
    from collective.lancedb.maintenance.status import collect_status

    every_range_now(world, page=50)
    one_pass(world)
    transaction.begin()
    report = collect_status(world.portal)
    found = report.values["outbox"]["reconcile"]  # type: ignore[index]
    # The drain after the pass may have started the next one (interval 0).
    assert found["last_pass"]["documents"] >= 2
    assert found["last_pass"]["queued"] == 0


def test_no_pass_runs_while_a_build_runs(world: World) -> None:  # noqa: F811
    # One document a tick: the build lasts several ticks.
    world.set_batch_limit(1)
    every_range_now(world, page=50)
    world.backend.delete_rows(world.table, [world.uid])
    transaction.begin()
    get_outbox(world.portal).request_build(now=0)
    transaction.commit()
    # The build's own ticks: the pass neither starts nor queues.
    ended = outbox(world).reconcile_ended_at
    cursor = outbox(world).reconcile_cursor
    queued = outbox(world).reconcile_queued_in_pass
    world.worker().tick()
    assert outbox(world).build is not None  # still building
    assert outbox(world).reconcile_cursor == cursor
    assert outbox(world).reconcile_ended_at == ended
    assert outbox(world).reconcile_queued_in_pass == queued
    # After the build, a pass runs again.
    world.drain(limit=100)
    assert outbox(world).build is None
    one_pass(world)
    assert stored(world).body_version == current(world)


def test_the_end_of_a_pass_asks_for_the_chunks_rescan(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing import plone

    asked: list[object] = []

    class Vectorize:
        @staticmethod
        def request_rescan(site: object) -> bool:
            asked.append(site)
            return True

    monkeypatch.setattr(plone, "_vectorize", lambda: Vectorize)
    every_range_now(world, page=50)
    one_pass(world)
    assert len(asked) >= 1


def test_the_rescan_is_asked_in_the_transaction_that_ends_the_pass(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing import plone

    class Conflicting:
        @staticmethod
        def request_rescan(site: object) -> bool:
            raise ConflictError()

    monkeypatch.setattr(plone, "_vectorize", lambda: Conflicting)
    every_range_now(world, page=50)
    ended = outbox(world).reconcile_ended_at
    for _ in range(5):
        world.worker().tick()
    # The end of the pass was taken back with the request: it never ends.
    assert outbox(world).reconcile_ended_at == ended


def test_a_failed_pass_leaves_the_rest_of_the_tick(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing import reconcile
    from collective.lancedb.maintenance import requests

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("catalog unreadable")

    monkeypatch.setattr(reconcile, "step", broken)
    every_range_now(world, page=50)
    transaction.begin()
    requests.request(world.portal, "drop_unused", now=0.0)
    transaction.commit()
    world.worker().tick()
    transaction.begin()
    # The request of the tick was still carried out after its commit, and
    # its result recorded.
    assert "drop_unused" not in requests.pending(world.portal)
    assert "drop_unused" in requests.results(world.portal)
    assert world.worker().status().last_error == "RuntimeError"


def test_a_pass_runs_on_a_site_whose_build_stopped_with_an_error(
    world: World,  # noqa: F811
) -> None:
    every_range_now(world, page=50)
    world.backend.delete_rows(world.table, [world.uid])
    transaction.begin()
    found = get_outbox(world.portal)
    found.request_build(now=0)
    found.fail_build("lance_error")
    transaction.commit()
    # A build that stopped waits for a person: the pass does not wait with it.
    assert outbox(world).build is not None
    one_pass(world)
    assert pending_of(world, world.uid) or stored(world).body_version == current(world)
