"""Binding the store again when no worker can take the lease (spec 02 7.1
(5), condition 02-F4).

A worker whose directory does not match the recorded store does not take
the lease, and binding needs the lease: only recover_store breaks the
circle, from an administrator's action in a writer process. These tests use
a real worker as the process's worker; nobody is made to hold the lease
beforehand.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction
from ZODB.POSException import ConflictError

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing import runner
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.plone import recover_store
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.store import MARKER_NAME
from collective.lancedb.store import STORE_KEY
from collective.lancedb.store import StoreBindRefused
from collective.lancedb.store import read_binding
from collective.lancedb.store import read_marker
from collective.lancedb.store import write_marker

pytestmark = pytest.mark.plone

T0 = 1_800_000_000.0


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


class World:
    def __init__(
        self, functional: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.portal = functional["portal"]
        self.db = functional["zodbDB"]
        self.directory = tmp_path / "lancedb"
        self.settings = Settings(
            role=Role.WRITER, uri=self.directory, client_home=tmp_path
        )
        self.clock = Clock()
        self.backend = FakeBackend()
        self.monkeypatch = monkeypatch
        self.worker = self.start_worker()

    def start_worker(self) -> IndexWorker:
        """A worker, as the one this process started (a new writer id, as
        after a restart)."""
        worker = IndexWorker(
            self.db,
            PloneSiteSource(),
            self.settings,
            backend_for=lambda root: self.backend,
            clock=self.clock,
        )
        self.monkeypatch.setattr(runner, "_worker", worker)
        return worker

    def restart(self) -> IndexWorker:
        """The process stops and starts again; the lease was given back."""
        lease.release(self.db, self.worker.writer_id)
        self.worker = self.start_worker()
        return self.worker

    def binding(self) -> Any:
        transaction.begin()
        return read_binding(self.portal._p_jar.root())

    def build_marker(self, site: Any = None) -> Any:
        transaction.begin()
        return build_store.load(site or self.portal)

    def recover(self, mode: str = "new", site: Any = None) -> Any:
        transaction.begin()
        with use_settings(self.settings):
            return recover_store(site or self.portal, self.db, self.settings, mode=mode)


@pytest.fixture
def world(
    functional: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    found = World(functional, tmp_path, monkeypatch)
    build_store.save(found.portal, Marker(READY, table_created=True))
    transaction.commit()
    # The first writer binds the empty directory.
    found.worker.tick()
    assert read_marker(found.directory) is not None
    assert found.binding() is not None
    yield found
    transaction.abort()


def break_store(world: World, how: str) -> None:
    if how == "store_id_mismatch":
        write_marker(world.directory, "an-old-copy")
    else:
        (world.directory / MARKER_NAME).unlink()


@pytest.fixture(params=["store_id_mismatch", "store_marker_missing"])
def stuck(world: World, request: pytest.FixtureRequest) -> World:
    """The directory no longer matches the record, and the process started
    again: its worker does not take the lease."""
    break_store(world, request.param)
    worker = world.restart()
    worker.tick()
    assert worker.status().blocked_reason == request.param
    assert not worker.status().holds_lease
    assert lease.read(world.db) is None
    return world


def test_new_binds_again_and_the_worker_takes_over(stuck: World) -> None:
    before = stuck.binding()
    binding = stuck.recover("new")
    assert binding.store_id == read_marker(stuck.directory)
    assert binding.store_id != before.store_id
    assert stuck.binding() == binding
    marker = stuck.build_marker()
    assert isinstance(marker, Marker) and marker.state == NOT_BUILT
    progress = get_outbox(stuck.portal).build_progress()
    assert progress is not None and progress.restart and progress.done == 0
    held = lease.read(stuck.db)
    assert held is not None and held.owner == stuck.worker.writer_id
    # The worker's next tick finds the store matching and writes again.
    stuck.worker.tick()
    status = stuck.worker.status()
    assert status.holds_lease
    assert status.blocked_reason is None


def test_refused_while_another_process_holds_the_lease(stuck: World) -> None:
    before = stuck.binding()
    marker_file = read_marker(stuck.directory)
    lease.acquire(stuck.db, "another-process", now=stuck.clock(), ttl=60)
    with pytest.raises(StoreBindRefused) as refused:
        stuck.recover("new")
    assert refused.value.reason == "lease_held"
    assert stuck.binding() == before
    assert read_marker(stuck.directory) == marker_file
    marker = stuck.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    held = lease.read(stuck.db)
    assert held is not None and held.owner == "another-process"


class CommitFailsOnce:
    def __init__(self) -> None:
        self.original = transaction.commit
        self.failed = False

    def __call__(self) -> None:
        if not self.failed:
            self.failed = True
            raise ConflictError("the binding's commit")
        self.original()


def test_failed_commit_then_the_same_worker_again(
    stuck: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = stuck.binding()
    monkeypatch.setattr(transaction, "commit", CommitFailsOnce())
    with pytest.raises(StoreBindRefused) as refused:
        stuck.recover("new")
    assert refused.value.reason == "conflict"
    # Nothing of the binding committed; the marker file was rewritten
    # (outside the ZODB) and the lease taken for this worker stays.
    assert stuck.binding() == before
    assert read_marker(stuck.directory) != before.store_id
    marker = stuck.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    held = lease.read(stuck.db)
    assert held is not None and held.owner == stuck.worker.writer_id
    binding = stuck.recover("new")
    assert binding.store_id == read_marker(stuck.directory)
    assert stuck.binding() == binding


def test_after_a_restart_another_worker_waits_for_the_lease_to_expire(
    stuck: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = stuck.binding()
    monkeypatch.setattr(transaction, "commit", CommitFailsOnce())
    with pytest.raises(StoreBindRefused):
        stuck.recover("new")
    # The process stops without giving the lease back (it was killed).
    first = stuck.worker
    second = stuck.start_worker()
    assert second.writer_id != first.writer_id
    with pytest.raises(StoreBindRefused) as refused:
        stuck.recover("new")
    assert refused.value.reason == "lease_held"
    assert stuck.binding() == before
    stuck.clock.now += second.worker_settings.lease_ttl + 1
    binding = stuck.recover("new")
    assert stuck.binding() == binding
    second.tick()
    assert second.status().holds_lease


def test_every_site_is_reset_in_the_binding_commit(
    stuck: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.catalog import build

    before = stuck.binding()
    original = build.reset
    calls: list[str] = []

    def reset_then_fail(site: Any, **kwargs: Any) -> Any:
        calls.append(site.getId())
        original(site, **kwargs)
        raise RuntimeError("a site's reset failed")

    monkeypatch.setattr(build, "reset", reset_then_fail)
    with pytest.raises(RuntimeError):
        stuck.recover("new")
    assert calls
    # Nothing committed: neither the binding nor any site's build.
    assert stuck.binding() == before
    marker = stuck.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    assert get_outbox(stuck.portal).build_progress() is None


def test_adopt_keeps_the_directory_and_the_builds(world: World) -> None:
    write_marker(world.directory, "the-copy-to-keep")
    worker = world.restart()
    worker.tick()
    assert worker.status().blocked_reason == "store_id_mismatch"
    binding = world.recover("adopt")
    assert binding.store_id == "the-copy-to-keep"
    assert read_marker(world.directory) == "the-copy-to-keep"
    marker = world.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    assert get_outbox(world.portal).build_progress() is None
    worker.tick()
    assert worker.status().holds_lease


def test_adopt_refused_when_the_store_matches(world: World) -> None:
    lease.release(world.db, world.worker.writer_id)
    before = world.binding()
    with pytest.raises(StoreBindRefused) as refused:
        world.recover("adopt")
    assert refused.value.reason == "store_ok"
    assert world.binding() == before


def test_refused_in_a_reader_process(stuck: World) -> None:
    stuck.settings = Settings(
        role=Role.READER, uri=stuck.directory, client_home=stuck.directory.parent
    )
    before = stuck.binding()
    with pytest.raises(StoreBindRefused) as refused:
        stuck.recover("new")
    assert refused.value.reason == "not_writer"
    assert stuck.binding() == before
    assert lease.read(stuck.db) is None


def test_refused_without_a_worker(
    stuck: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_worker", None)
    with pytest.raises(StoreBindRefused) as refused:
        stuck.recover("new")
    assert refused.value.reason == "no_worker"
    assert lease.read(stuck.db) is None


def test_the_store_key_is_untouched_by_the_normal_start(stuck: World) -> None:
    # Normal ticks never relax the check: still blocked, nothing rebound.
    before = stuck.binding()
    for _ in range(3):
        stuck.worker.tick()
    assert stuck.worker.status().blocked_reason is not None
    assert stuck.binding() == before
    assert STORE_KEY in stuck.portal._p_jar.root()


def test_the_status_page_opens_while_the_store_does_not_match(
    world: World,
    site: Any,
) -> None:
    # The process starts and serves pages; only its worker does not write.
    # The administrator reaches the page where the recovery is offered.
    break_store(world, "store_id_mismatch")
    worker = world.restart()
    worker.tick()
    transaction.commit()
    with use_settings(world.settings):
        browser = site.status()
    assert browser.headers["status"].startswith("200")
    assert "store_id_mismatch" in browser.contents


@pytest.mark.parametrize(
    ("patched", "reason"),
    [
        ("is_network_filesystem", "network_filesystem"),
        ("probe_writable", "not_writable"),
    ],
)
def test_refused_while_the_worker_is_stopped_for_another_reason(
    world: World, monkeypatch: pytest.MonkeyPatch, patched: str, reason: str
) -> None:
    # Binding a new store would set every site to not built, and a worker
    # that cannot write for another reason would never build them.
    from collective.lancedb import store

    break_store(world, "store_id_mismatch")
    if patched == "is_network_filesystem":
        monkeypatch.setattr(store, patched, lambda fstype: True)
    else:
        monkeypatch.setattr(store, patched, lambda path: False)
    worker = world.restart()
    worker.tick()
    assert worker.status().blocked_reason == reason
    before = world.binding()
    with pytest.raises(StoreBindRefused) as refused:
        world.recover("new")
    assert refused.value.reason == "worker_blocked"
    assert world.binding() == before
    marker = world.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    assert lease.read(world.db) is None


def test_store_reasons_are_the_store_checks_that_block() -> None:
    from collective.lancedb.indexing.plone import STORE_REASONS
    from collective.lancedb.store import StoreCheck

    blocking = set(StoreCheck) - {StoreCheck.OK, StoreCheck.UNBOUND_EMPTY}
    assert {check.value for check in blocking} == STORE_REASONS
