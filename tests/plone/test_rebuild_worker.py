"""A rebuild driven by the worker through the Plone session (spec 08, 5):
after_commit advances it one step per tick, writes wait in the outbox, and
flow into the new table after the switch."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from plone import api

pytestmark = pytest.mark.plone


class HookedBackend(FakeBackend):
    """Runs ``during`` inside maintenance or the verifying read."""

    def __init__(self) -> None:
        super().__init__()
        self.during_maintain: Any = None
        self.during_row_keys: Any = None

    def maintain(self, table: Any, policy: Any, *, should_continue: Any = None):  # type: ignore[no-untyped-def]
        if self.during_maintain is not None:
            self.during_maintain()
        return super().maintain(table, policy, should_continue=should_continue)

    def row_keys(self, table: Any, site_id: str) -> Any:
        if self.during_row_keys is not None:
            self.during_row_keys()
        return super().row_keys(table, site_id)


TTL = 0.3
SHORT = WorkerSettings(lease_ttl=TTL, write_margin=0.09, keepalive_max_seconds=5)


class Rig:
    def __init__(self, functional: Any, tmp_path: Path) -> None:
        login(functional["app"], SITE_OWNER_NAME)
        self.portal = functional["portal"]
        self.db = functional["zodbDB"]
        self.backend = HookedBackend()
        self.settings = Settings(
            role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path
        )
        self.worker = IndexWorker(
            self.db,
            PloneSiteSource(),
            self.settings,
            backend_for=lambda root: self.backend,
            worker_settings=SHORT,
        )

    def tick(self, times: int = 1) -> None:
        for _ in range(times):
            self.worker.tick()
        transaction.begin()

    def settle(self) -> None:
        """Until the build is over and no work waits."""
        for _ in range(20):
            self.tick()
            outbox = get_outbox(self.portal)
            if outbox.build_progress() is None and not outbox.count_states()["pending"]:
                return
        raise AssertionError("the outbox did not drain")

    def start(self) -> int:
        with use_settings(self.settings):
            seq = rebuild.start(self.portal, now=time.time())
        transaction.commit()
        return seq

    def until_switched(self, limit: int = 50) -> None:
        for _ in range(limit):
            self.tick()
            if manifest.writes_held(self.portal) is None:
                return
        raise AssertionError("the rebuild did not switch")

    def uids_in(self, table: Any) -> set[str]:
        return {row["uid"] for row in self.backend._tables[table].rows}


@pytest.fixture
def rig(functional: Any, tmp_path: Path) -> Rig:
    found = Rig(functional, tmp_path)
    for number in range(3):
        api.content.create(
            container=found.portal, type="Document", id=f"doc{number}", title="T"
        )
    transaction.commit()
    found.settle()
    return found


def test_rebuild_from_start_to_switch(rig: Rig) -> None:
    old = manifest.active_table(rig.portal)
    uids = {rig.portal[f"doc{n}"].UID() for n in range(3)}
    rig.start()
    assert manifest.writes_held(rig.portal) == "rebuild"
    rig.until_switched()
    new = manifest.active_table(rig.portal)
    assert new != old
    assert uids <= rig.uids_in(new)
    assert manifest.previous_table(rig.portal) == old


def edit(rig: Rig, name: str, title: str) -> None:
    document = rig.portal[name]
    document.title = title
    document.reindexObject()
    transaction.commit()


def title_in(rig: Rig, table: Any, uid: str) -> str:
    (row,) = [r for r in rig.backend._tables[table].rows if r["uid"] == uid]
    return str(row["title"])


def take_lease(rig: Rig) -> None:
    """Another process holds the lease from now on (as after a takeover)."""
    from persistent.mapping import PersistentMapping

    manager = transaction.TransactionManager()
    connection = rig.db.open(transaction_manager=manager)
    connection.root()[lease.LEASE_KEY] = PersistentMapping(
        {
            "owner": "another-process",
            "until": time.time() + 600,
            "acquired_at": time.time(),
        }
    )
    manager.commit()
    connection.close()


def give_lease_back(rig: Rig) -> None:
    lease.release(rig.db, "another-process")


def wait_for_the_keepalive() -> None:
    # The keepalive looks every TTL / 3: give it a few turns to see the
    # lease gone.
    time.sleep(TTL)


def test_held_site_takes_no_outbox_work(rig: Rig) -> None:
    old = manifest.active_table(rig.portal)
    uid = rig.portal["doc0"].UID()
    rig.start()
    edit(rig, "doc0", "During")
    rig.tick(2)
    assert get_outbox(rig.portal).count_states()["pending"] == 1  # waits
    assert title_in(rig, old, uid) == "T"  # the active table is not written


def test_edits_during_rebuild_appear_after_switch(rig: Rig) -> None:
    uid = rig.portal["doc0"].UID()
    rig.start()
    edit(rig, "doc0", "During")
    api.content.create(container=rig.portal, type="Document", id="new", title="N")
    transaction.commit()
    new_uid = rig.portal["new"].UID()
    rig.until_switched()
    rig.settle()
    new = manifest.active_table(rig.portal)
    assert title_in(rig, new, uid) == "During"
    assert new_uid in rig.uids_in(new)


def test_work_flows_to_new_table_after_switch(rig: Rig) -> None:
    old = manifest.active_table(rig.portal)
    uid = rig.portal["doc1"].UID()
    rig.start()
    rig.until_switched()
    edit(rig, "doc1", "After")
    rig.settle()
    new = manifest.active_table(rig.portal)
    assert title_in(rig, new, uid) == "After"
    assert title_in(rig, old, uid) == "T"  # the previous table is left alone


def test_after_commit_runs_after_the_outbox_commit_and_only_with_lease(
    rig: Rig,
) -> None:
    rig.start()
    take_lease(rig)  # the worker's lease was taken over
    time.sleep(TTL)  # and the worker's own term ran out
    rig.tick(3)
    stored = rebuild_record(rig)
    assert not stored["table_ready"] and stored["copied"] == 0  # no step
    give_lease_back(rig)
    rig.until_switched()


def rebuild_record(rig: Rig) -> dict[str, Any]:
    from zope.annotation.interfaces import IAnnotations

    return dict(IAnnotations(rig.portal)[manifest.REBUILD_KEY])


def test_rebuild_stops_when_keepalive_is_lost(rig: Rig) -> None:
    old = manifest.active_table(rig.portal)
    rig.start()

    def lose() -> None:
        rig.backend.during_maintain = None
        take_lease(rig)
        wait_for_the_keepalive()

    rig.backend.during_maintain = lose  # the check step maintains first
    for _ in range(20):
        rig.tick()
        if not rig.worker.status().holds_lease:
            break
    assert not rig.worker.status().holds_lease
    assert manifest.writes_held(rig.portal) == "rebuild"  # not switched
    assert manifest.active_table(rig.portal) == old
    give_lease_back(rig)
    rig.until_switched()  # the next holder does the step again


def test_no_write_after_keepalive_is_lost_during_verification(rig: Rig) -> None:
    old = manifest.active_table(rig.portal)
    rig.start()

    def lose() -> None:
        rig.backend.during_row_keys = None
        take_lease(rig)
        wait_for_the_keepalive()

    rig.backend.during_row_keys = lose
    for _ in range(20):
        rig.tick()
        if not rig.worker.status().holds_lease:
            break
    assert not rig.worker.status().holds_lease
    # Neither the switch nor the published version was written.
    assert manifest.active_table(rig.portal) == old
    from collective.lancedb.indexing.state import get_writer_state

    state = get_writer_state(rig.portal)
    assert state is not None and state.published().table == old
    assert not rebuild_record(rig).get("switched_at")
    give_lease_back(rig)
    rig.until_switched()


def test_after_commit_is_true_only_when_the_rebuild_made_a_step(rig: Rig) -> None:
    from contextlib import contextmanager

    from collective.lancedb.site import site_id_of

    rig.start()

    @contextmanager
    def keepalive() -> Any:
        class Keep:
            def may_continue(self) -> bool:
                return True

        yield Keep()

    def run(lease_ok: bool) -> bool:
        with PloneSiteSource().open(rig.portal._p_jar, site_id_of(rig.portal)) as s:
            return s.after_commit(
                rig.backend,
                s.state,
                now=time.time(),
                lease_ok=lambda: lease_ok,
                keepalive=keepalive,
            ).did

    # Too little of the lease left: no step, so the worker may wait.
    assert run(lease_ok=False) is False
    assert not rebuild_record(rig)["table_ready"]
    assert run(lease_ok=True) is True  # the new table was made
    assert rebuild_record(rig)["table_ready"]
    transaction.abort()


def test_other_sites_keep_working_while_one_is_held(rig: Rig, functional: Any) -> None:
    from Products.CMFPlone.factory import addPloneSite
    from zope.component.hooks import getSite
    from zope.component.hooks import setSite

    previous = getSite()
    with use_settings(rig.settings):  # the profile is applied by a writer
        other = addPloneSite(
            functional["app"],
            "other",
            setup_content=False,
            extension_ids=(
                "plone.app.contenttypes:default",
                "collective.lancedb:default",
            ),
        )
    setSite(other)
    api.content.create(container=other, type="Document", id="o0", title="Other")
    setSite(previous)
    transaction.commit()
    uid = other["o0"].UID()
    rig.start()  # holds writes of /plone only
    edit(rig, "doc0", "During")
    rig.tick(3)
    # /plone waits; /other is written all along.
    assert get_outbox(rig.portal).count_states()["pending"] == 1
    assert get_outbox(other).count_states()["pending"] == 0
    assert uid in rig.uids_in(manifest.active_table(other))
    assert manifest.writes_held(other) is None
