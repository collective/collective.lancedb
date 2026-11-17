"""The build marker with the real worker (functional layer, fake backend)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from plone.registry.interfaces import IRecordModifiedEvent
from zope.component import getGlobalSiteManager
from zope.component.hooks import getSite

from collective.lancedb import reasons
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.catalog import build
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.gate import search_gate
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSession
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import BuildUnavailable
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

from .conftest import role

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def portal(functional: Any) -> Any:
    login(functional["app"], SITE_OWNER_NAME)
    return functional["portal"]


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def worker(functional: Any, backend: FakeBackend, tmp_path: Path) -> IndexWorker:
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    return IndexWorker(
        functional["zodbDB"],
        PloneSiteSource(),
        settings,
        backend_for=lambda root: backend,
        worker_settings=WorkerSettings(batch_limit=2),
    )


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bool]]:
    """The restart flag of each request_build call."""
    calls: list[bool] = []
    original = Outbox.request_build

    def spy(self: Any, *, now: int, restart: bool = False) -> bool:
        calls.append(restart)
        return original(self, now=now, restart=restart)

    monkeypatch.setattr(Outbox, "request_build", spy)
    yield calls


def marker(portal: Any) -> Marker:
    transaction.begin()  # see what the worker committed
    found = build_store.load(portal)
    assert isinstance(found, Marker)
    return found


def documents(portal: Any, count: int) -> list[str]:
    uids = [
        api.content.create(container=portal, type="Document", id=f"d{n}").UID()
        for n in range(count)
    ]
    transaction.commit()
    return uids


def tick_until(worker: IndexWorker, portal: Any, state: str, limit: int = 40) -> None:
    for _ in range(limit):
        worker.tick()
        if marker(portal).state == state:
            return
    raise AssertionError(f"the marker did not become {state}")


def generations(backend: FakeBackend, portal: Any, uids: list[str]) -> set[str]:
    states = backend.row_states(active_table(portal), uids)
    assert set(states) == set(uids)
    return {state.generation for state in states.values()}


def test_sync_runs_in_begin_tick_once_per_site_tick(
    portal: Any, worker: IndexWorker, requests: list[bool]
) -> None:
    assert marker(portal).state == NOT_BUILT
    worker.tick()
    assert requests == [False]
    assert marker(portal).state == BUILDING
    worker.tick()
    worker.tick()
    assert requests == [False]


def test_opening_a_session_without_a_tick_does_not_start_a_build(
    portal: Any, functional: Any, requests: list[bool]
) -> None:
    source = PloneSiteSource()
    connection = functional["zodbDB"].open()
    try:
        (site_id,) = source.site_ids(connection)
        with source.open(connection, site_id):
            pass
    finally:
        connection.close()
    assert requests == []
    assert marker(portal).state == NOT_BUILT


def test_marker_times_are_seconds(portal: Any, worker: IndexWorker) -> None:
    before = time.time()
    tick_until(worker, portal, READY)
    found = marker(portal)
    assert found.started is not None and found.finished is not None
    assert before - 5 <= found.started <= found.finished <= time.time() + 5


def test_build_does_not_advance_in_the_tick_that_requested_it(
    portal: Any, worker: IndexWorker
) -> None:
    documents(portal, 3)
    worker.tick()
    transaction.begin()
    progress = get_outbox(portal).build_progress()
    assert progress is not None and progress.done == 0
    assert marker(portal).state == BUILDING
    worker.tick()
    worker.tick()
    worker.tick()
    transaction.begin()
    progress = get_outbox(portal).build_progress()
    assert progress is None or progress.done > 0


def test_reset_during_a_running_build_restarts_the_cursor(
    portal: Any, worker: IndexWorker, backend: FakeBackend
) -> None:
    uids = documents(portal, 6)
    # Run until the build has passed a few uids, not all of them.
    for _ in range(20):
        worker.tick()
        transaction.begin()
        progress = get_outbox(portal).build_progress()
        if progress is not None and 0 < progress.done < len(uids):
            break
    else:
        raise AssertionError("the build did not stop in the middle")
    first = get_outbox(portal).build_generation()
    build.reset(portal)
    transaction.commit()
    tick_until(worker, portal, READY)
    transaction.begin()
    assert get_outbox(portal).build_progress() is None
    written = generations(backend, portal, uids)
    # Every uid, the first ones too, was written by the new build.
    assert len(written) == 1
    (generation,) = written
    assert first is not None and generation > first


def test_failed_then_reset_then_ready(
    portal: Any,
    worker: IndexWorker,
    backend: FakeBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uids = documents(portal, 3)

    def unavailable(self: Any, after: Any, limit: int) -> list[str]:
        raise BuildUnavailable("uid_index_missing")

    monkeypatch.setattr(PloneSession, "build_uids", unavailable)
    tick_until(worker, portal, FAILED)
    assert marker(portal).reason == "uid_index_missing"
    with role(Role.WRITER):
        assert search_gate(portal).reason == reasons.BUILD_FAILED
    monkeypatch.undo()
    build.reset(portal)
    transaction.commit()
    assert marker(portal).state == NOT_BUILT
    worker.tick()
    assert marker(portal).state == BUILDING
    tick_until(worker, portal, READY)
    transaction.begin()
    # No record with the old error is left.
    assert get_outbox(portal).build_progress() is None
    assert len(generations(backend, portal, uids)) == 1


def test_reset_from_another_connection_is_picked_up_by_the_worker(
    portal: Any, worker: IndexWorker, backend: FakeBackend, requests: list[bool]
) -> None:
    uids = documents(portal, 2)
    tick_until(worker, portal, READY)
    before = generations(backend, portal, uids)
    # The test's connection stands for an administrator's request.
    build.reset(portal)
    transaction.commit()
    assert requests[-1] is True
    tick_until(worker, portal, READY)
    after = generations(backend, portal, uids)
    assert len(after) == 1 and max(after) > max(before)


def test_marker_writes_happen_with_site_hook_set(
    portal: Any, worker: IndexWorker
) -> None:
    seen: list[Any] = []

    def handler(event: Any) -> None:
        site = getSite()
        seen.append(None if site is None else site_id_of(site))

    registry = getGlobalSiteManager()
    registry.registerHandler(handler, (IRecordModifiedEvent,))
    try:
        tick_until(worker, portal, READY)
    finally:
        registry.unregisterHandler(handler, (IRecordModifiedEvent,))
    assert seen
    assert set(seen) == {site_id_of(portal)}
