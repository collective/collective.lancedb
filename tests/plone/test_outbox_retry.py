"""Edits through the real publisher while the worker ticks (form d).

The changes go to a FileStorage (the conflict layer), so conflicts resolve
as in production. Edits are real form submissions through Zope's WSGI
publisher, which retries a request that hits a ConflictError. Every
publication and every tick is recorded as a start and an end; a missing
end makes the run unjudged.
"""

from __future__ import annotations

import faulthandler
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.app.testing import login
from plone.testing.zope import Browser
from tests.versions import ANY_ROW
from zope.component import getGlobalSiteManager

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.slow,
    # Plone's own edit form template calls a deprecated helper on every
    # rendering; this test renders it thousands of times.
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

ROUNDS = int(os.environ.get("LANCEDB_RETRY_ROUNDS", "100"))
#: A test that runs longer is stopped and fails (each takes about a minute
#: on a workstation); CI must not wait for a hung test.
LIMIT_SECONDS = 300


@pytest.fixture(autouse=True)
def time_limit() -> Iterator[None]:
    # A hang can sit in native code, where no Python check runs: dump every
    # thread and exit non-zero instead.
    faulthandler.dump_traceback_later(LIMIT_SECONDS, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True)
def no_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    # Thousands of commits each wait for fsync, which is slow on a loaded
    # disk or in a container; durability after a crash is not what these
    # tests check, conflict resolution is.
    import importlib

    # The package exports a class of the same name: patch the module.
    module = importlib.import_module("ZODB.FileStorage.FileStorage")
    monkeypatch.setattr(module, "fsync", None)


@dataclass
class Record:
    """Starts and ends of publications and ticks."""

    events: list[tuple[str, str]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, kind: str, event: str) -> None:
        with self.lock:
            self.events.append((kind, event))

    def count(self, kind: str, event: str) -> int:
        return sum(1 for k, e in self.events if (k, e) == (kind, event))

    def judged(self, kind: str) -> bool:
        ends = sum(1 for k, e in self.events if k == kind and e != "start")
        return self.count(kind, "start") == ends


@pytest.fixture
def record() -> Iterator[Record]:
    from ZPublisher.interfaces import IPubFailure
    from ZPublisher.interfaces import IPubStart
    from ZPublisher.interfaces import IPubSuccess

    found = Record()

    def started(event: Any) -> None:
        found.add("publish", "start")

    def succeeded(event: Any) -> None:
        found.add("publish", "success")

    def failed(event: Any) -> None:
        found.add("publish", "retry" if event.retry else "failure")

    registry = getGlobalSiteManager()
    handlers = [(started, IPubStart), (succeeded, IPubSuccess), (failed, IPubFailure)]
    for handler, interface in handlers:
        registry.registerHandler(handler, (interface,))
    yield found
    for handler, interface in handlers:
        registry.unregisterHandler(handler, (interface,))


class PausingBackend(FakeBackend):
    """Holds the tick inside apply until told to go on."""

    def __init__(self) -> None:
        super().__init__()
        self.inside = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()

    def apply(self, table: Any, batch: Any) -> Any:
        self.inside.set()
        self.go_on.wait(30)
        return super().apply(table, batch)


@dataclass
class Scene:
    portal: Any
    browser: Browser
    worker: IndexWorker
    backend: PausingBackend
    record: Record
    documents: list[str]

    def edit(self, number: int) -> None:
        name = self.documents[number % len(self.documents)]
        self.browser.open(f"{self.portal.absolute_url()}/{name}/@@edit")
        self.browser.getControl(
            name="form.widgets.IDublinCore.title"
        ).value = f"Edit {number}"
        self.browser.getControl(name="form.buttons.save").click()

    def tick(self) -> None:
        self.record.add("tick", "start")
        before = self.worker.status().conflicts
        try:
            self.worker.tick()
        except Exception:
            self.record.add("tick", "error")
            raise
        outcome = "conflict" if self.worker.status().conflicts > before else "done"
        self.record.add("tick", outcome)


@pytest.fixture
def scene(conflict: Any, record: Record, tmp_path: Path) -> Scene:
    portal = conflict["portal"]
    login(conflict["app"], SITE_OWNER_NAME)
    names = []
    for number in range(5):
        api.content.create(container=portal, type="Document", id=f"doc{number}")
        names.append(f"doc{number}")
    transaction.commit()
    backend = PausingBackend()
    worker = IndexWorker(
        conflict["zodbDB"],
        PloneSiteSource(),
        Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path),
        backend_for=lambda root: backend,
    )
    worker.tick()  # the table exists, the first jobs are done
    browser = Browser(conflict["app"])
    browser.handleErrors = False
    browser.addHeader("Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}")
    return Scene(portal, browser, worker, backend, record, names)


def queue(portal: Any, size: int) -> None:
    transaction.begin()
    outbox = get_outbox(portal)
    for number in range(size):
        outbox.add(f"pre-{number:05d}", "upsert", now=time.time_ns() // 1000 + 10**12)
    transaction.commit()


def _edit_during_tick(scene: Scene, number: int) -> None:
    # An edit first, so the tick has work and reaches the write.
    scene.edit(number + 20_000)
    scene.backend.go_on.clear()
    scene.backend.inside.clear()
    ticker = threading.Thread(target=scene.tick)
    ticker.start()
    assert scene.backend.inside.wait(30)
    scene.edit(number)  # commits while the tick holds its transaction open
    scene.backend.go_on.set()
    ticker.join(60)
    assert not ticker.is_alive()


@pytest.mark.parametrize("size", [0, 100, 1000])
def test_edit_requests_succeed_through_publisher_retry(
    scene: Scene, size: int, record_property: Any
) -> None:
    queue(scene.portal, size)
    for number in range(ROUNDS):
        _edit_during_tick(scene, number)
        # Then a sweep commits first and an edit follows (case C).
        scene.tick()
        scene.edit(number + 10_000)
    record = scene.record
    summary = {
        "publications": record.count("publish", "start"),
        "succeeded": record.count("publish", "success"),
        "retried": record.count("publish", "retry"),
        "failed": record.count("publish", "failure"),
        "ticks": record.count("tick", "start"),
        "tick_conflicts": record.count("tick", "conflict"),
        "sweep_conflicts": scene.worker.status().sweep_conflicts,
    }
    record_property("calls", summary)
    assert record.judged("publish")
    assert record.judged("tick")
    # Every edit request succeeds (each started form view and save).
    assert summary["failed"] == 0
    # Every publication ended in success or in a retry that later succeeded.
    assert summary["succeeded"] + summary["retried"] == summary["publications"]
    transaction.begin()
    assert scene.portal[scene.documents[(ROUNDS - 1) % 5]].Title().startswith("Edit")
    assert summary["tick_conflicts"] == 0


def test_no_job_is_lost(scene: Scene) -> None:
    for number in range(min(ROUNDS, 20)):
        _edit_during_tick(scene, number)
    for _ in range(5):
        scene.tick()
    transaction.begin()
    outbox = get_outbox(scene.portal)
    assert outbox.count_states()["pending"] == 0
    assert outbox.pending_count() == 0
    table = active_table(scene.portal)
    uids = [scene.portal[name].UID() for name in scene.documents]
    predicate = Predicate(
        site_id=site_id_of(scene.portal),
        acl=UNRESTRICTED,
        dates=ANY_TIME,
        uids=tuple(uids),
    )
    titles = {
        uid: text.title
        for uid, text in scene.backend.fetch_texts(
            table, predicate, current=ANY_ROW
        ).items()
    }
    for uid, name in zip(uids, scene.documents, strict=True):
        assert titles[uid] == scene.portal[name].Title()


def test_worker_ticks_do_not_conflict_under_continuous_edits(scene: Scene) -> None:
    stop = threading.Event()
    completed = {"n": 0}

    def edits() -> None:
        number = 0
        while not stop.is_set():
            scene.edit(number)
            number += 1
            stop.wait(0.1)

    editor = threading.Thread(target=edits)
    editor.start()
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            before = scene.worker.status().rows_written
            scene.tick()
            completed["n"] += scene.worker.status().rows_written - before
    finally:
        stop.set()
        editor.join(30)
    assert scene.record.judged("tick")
    assert scene.record.count("tick", "conflict") == 0
    assert completed["n"] > 0  # real work done during the edits


def test_worker_commit_conflict_with_edit(scene: Scene) -> None:
    # The tick writes doc0 while a request edits doc0 again and commits
    # first: the tick resolves or conflicts and redoes; nothing is lost and
    # the row ends with the last edit's text.
    _edit_during_tick(scene, 5)  # doc0 is "Edit 20005" in the tick, then "Edit 5"
    for _ in range(5):
        scene.tick()
        transaction.begin()
        if get_outbox(scene.portal).count_states()["pending"] == 0:
            break
    assert get_outbox(scene.portal).count_states() == {
        **get_outbox(scene.portal).count_states(),
        "pending": 0,
        "dead": 0,
    }
    uid = scene.portal["doc0"].UID()
    by_uid = Predicate(
        site_id=site_id_of(scene.portal), acl=UNRESTRICTED, dates=ANY_TIME, uids=(uid,)
    )
    texts = scene.backend.fetch_texts(
        active_table(scene.portal), by_uid, current=ANY_ROW
    )
    assert texts[uid].title == "Edit 5"
    assert scene.record.judged("tick")
    assert scene.record.count("tick", "error") == 0
