"""The worker with the real vectorize on a site with vector search on.

The worker ticks the site through the Plone session: after_apply notes what
was written, after_commit embeds with a fake model. Shown here: a table
switch keeps the chunks, a rollback has them checked against the table
taken back (spec 09 6.6), and the after_apply contract of spec 02
section 15 (02-F2) with real chunk writes.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
import transaction
from tests.plone.catalog.test_end_to_end import World
from tests.plone.catalog.test_end_to_end import world  # noqa: F401
from tests.plone.test_rebuild_worker import Rig
from tests.plone.test_rebuild_worker import edit
from tests.plone.test_rebuild_worker import rig  # noqa: F401
from ZODB.POSException import ConflictError

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.config import use_settings
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from collective.lancedb.site import site_id_of
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import state_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


class Vector:
    def __init__(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        self.rig = rig
        self.model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
        )
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
        monkeypatch.setattr(
            vectorize, "shared_provider", lambda model_id, **kwargs: self.model
        )
        monkeypatch.setenv(THREADS_ENV, "2")
        self.chunks = chunks_table_name(site_id_of(rig.portal))

    def switch_on(self) -> None:
        portal = self.rig.portal
        # What the add-on's install does; nothing when the record exists.
        ensure_record(portal)
        portal.portal_registry["collective.lancedb.vector_enabled"] = True
        transaction.commit()

    def state(self) -> Any:
        transaction.begin()
        found = state_of(self.rig.portal)
        assert found is not None
        return found

    def until_ready(self, limit: int = 100) -> None:
        for _ in range(limit):
            self.rig.tick()
            state = self.state()
            ready = state.state == "ready" and not len(state.pending)
            if ready and not self.rig.worker.tick():
                transaction.begin()
                return
        raise AssertionError(f"vector search did not get ready: {self.state().state}")

    def embedded(self) -> int:
        return sum(len(texts) for kind, texts in self.model.calls if kind == "passages")

    def chunk_acl(self, uid: str) -> set[tuple[str, ...]]:
        """The ACL of each of the document's chunks, as sorted tuples."""
        rows = self.rig.backend._tables[self.chunks].rows
        return {
            tuple(sorted(row["allowed_roles_and_users"]))
            for row in rows
            if row["uid"] == uid
        }

    def chunk_generation(self, uid: str) -> str | None:
        return self.rig.backend.chunk_generations(self.chunks, [uid]).get(uid)

    def document_generation(self, uid: str) -> str:
        table = manifest.active_table(self.rig.portal)
        return str(self.rig.backend.row_states(table, [uid])[uid].generation)


@pytest.fixture
def vector(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Vector:  # noqa: F811
    found = Vector(rig, monkeypatch)
    found.switch_on()
    found.until_ready()
    return found


def uid_of(rig: Rig, name: str) -> str:  # noqa: F811
    uid: str = rig.portal[name].UID()
    return uid


def test_every_document_is_embedded_once_on(rig: Rig, vector: Vector) -> None:  # noqa: F811
    for number in range(3):
        uid = uid_of(rig, f"doc{number}")
        assert vector.chunk_generation(uid) == vector.document_generation(uid)
    assert rig.worker.status().last_error is None


def test_rebuild_switch_keeps_chunks_and_skips_them_by_generation(
    rig: Rig,  # noqa: F811
    vector: Vector,
) -> None:
    embedded = vector.embedded()
    old = manifest.active_table(rig.portal)
    rig.start()
    rig.until_switched()
    assert manifest.active_table(rig.portal) != old
    vector.until_ready()
    # The copy kept every generation: nothing was embedded again.
    assert vector.embedded() == embedded
    for number in range(3):
        uid = uid_of(rig, f"doc{number}")
        assert vector.chunk_generation(uid) == vector.document_generation(uid)


def test_rollback_rescans_chunks_against_the_restored_table(
    rig: Rig,  # noqa: F811
    vector: Vector,
) -> None:
    uid = uid_of(rig, "doc1")
    before_switch = vector.document_generation(uid)
    rig.start()
    rig.until_switched()
    edit(rig, "doc1", "Edited after the switch")
    vector.until_ready()
    assert vector.chunk_generation(uid) != before_switch  # the edit's chunks
    # The previous table comes back: it has doc1 as it was at the switch.
    transaction.begin()
    with use_settings(rig.settings):
        rebuild.rollback(
            rig.portal, rig.backend, ensure_writer_state(rig.portal), now=time.time()
        )
    transaction.commit()
    assert vector.document_generation(uid) == before_switch
    embedded = vector.embedded()
    # The next tick sees the epoch move and compares every document again
    # (vector search answers chunks_not_built until it is done): only doc1
    # differs, and is embedded again from the table taken back.
    vector.until_ready()
    assert vector.chunk_generation(uid) == before_switch
    assert vector.embedded() > embedded
    for number in (0, 2):
        other = uid_of(rig, f"doc{number}")
        assert vector.chunk_generation(other) == vector.document_generation(other)


class FailingChunks:
    """Makes the chunk writes of after_apply fail with ``error``."""

    def __init__(self, rig: Rig, error: BaseException) -> None:  # noqa: F811
        self.rig = rig
        self.error = error
        self.armed = True
        self.original = rig.backend.delete_chunks

    def __call__(self, table: Any, uids: Any) -> int:
        if self.armed:
            self.armed = False
            raise self.error
        result: int = self.original(table, uids)
        return result


def delete(rig: Rig, name: str) -> None:  # noqa: F811
    from plone import api

    transaction.begin()
    api.content.delete(obj=rig.portal[name])
    transaction.commit()


def test_chunk_failure_in_after_apply_keeps_keyword_writes(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = uid_of(rig, "doc2")
    failing = FailingChunks(rig, BackendError("chunks table broken"))
    monkeypatch.setattr(rig.backend, "delete_chunks", failing)
    delete(rig, "doc2")
    rig.tick()
    # The keyword side wrote the delete and completed the work.
    table = manifest.active_table(rig.portal)
    assert rig.backend.row_states(table, [uid])[uid].is_deleted
    assert rig.worker.status().conflicts == 0
    state = vector.state()
    assert state.after_apply_failures == 1
    assert state.last_error == "BackendError"
    # The comparison it asked for started in the same worker tick
    # (after_commit) and removed the chunks that the failure left; it is
    # over once a tick finds no such chunks any more.
    assert not state.missed
    assert vector.chunk_generation(uid) is None
    vector.until_ready()
    assert vector.chunk_generation(uid) is None


def test_rollback_removes_chunks_of_a_document_the_restored_table_lacks(
    rig: Rig,  # noqa: F811
    vector: Vector,
) -> None:
    rig.start()
    rig.until_switched()
    # Made after the switch: the previous table has no row for it.
    api.content.create(container=rig.portal, type="Document", id="late", title="Late")
    transaction.commit()
    uid = uid_of(rig, "late")
    vector.until_ready()
    assert vector.chunk_generation(uid) == vector.document_generation(uid)
    kept = uid_of(rig, "doc0")
    transaction.begin()
    with use_settings(rig.settings):
        rebuild.rollback(
            rig.portal, rig.backend, ensure_writer_state(rig.portal), now=time.time()
        )
    transaction.commit()
    table = manifest.active_table(rig.portal)
    assert uid not in rig.backend.row_states(table, [uid])
    assert vector.chunk_generation(uid) is not None
    # The comparison that follows finds the chunks without a row and
    # removes them; the other documents keep theirs.
    vector.until_ready()
    assert vector.chunk_generation(uid) is None
    assert vector.chunk_generation(kept) == vector.document_generation(kept)


def test_conflict_error_from_after_apply_aborts_the_tick(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = uid_of(rig, "doc2")
    failing = FailingChunks(rig, ConflictError("vector record"))
    monkeypatch.setattr(rig.backend, "delete_chunks", failing)
    conflicts = rig.worker.status().conflicts
    delete(rig, "doc2")
    rig.tick()
    assert rig.worker.status().conflicts == conflicts + 1
    from collective.lancedb.indexing.outbox import get_outbox

    transaction.begin()
    assert get_outbox(rig.portal).count_states()["pending"] >= 1
    # The next tick writes the same delete again and completes it.
    vector.until_ready()
    transaction.begin()
    assert get_outbox(rig.portal).count_states()["pending"] == 0
    table = manifest.active_table(rig.portal)
    assert rig.backend.row_states(table, [uid])[uid].is_deleted
    assert vector.chunk_generation(uid) is None


def test_real_conflict_on_the_vector_record_aborts_the_tick_and_is_redone(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No exception is injected: while the worker's tick notes a written
    # document as pending, a request in another connection commits a change
    # of the same record first. The storage refuses the worker's commit.
    uid = uid_of(rig, "doc1")
    real_after_apply = vectorize.after_apply
    interfered: list[str] = []

    def after_apply_then_another_commit(site: Any, *args: Any) -> None:
        real_after_apply(site, *args)
        if interfered:
            return
        interfered.append(uid)
        manager = transaction.TransactionManager()
        connection = rig.db.open(transaction_manager=manager)
        try:
            other = connection.root()["Application"].unrestrictedTraverse(
                "/".join(site.getPhysicalPath()).lstrip("/")
            )
            state = state_of(other)
            assert state is not None
            state.pending[uid] = 3
            manager.commit()
        finally:
            connection.close()

    monkeypatch.setattr(vectorize, "after_apply", after_apply_then_another_commit)
    conflicts = rig.worker.status().conflicts
    edit(rig, "doc1", "Edited while a request writes the record")
    rig.tick()
    assert interfered == [uid]
    assert rig.worker.status().conflicts == conflicts + 1
    from collective.lancedb.indexing.outbox import get_outbox

    transaction.begin()
    assert get_outbox(rig.portal).count_states()["pending"] >= 1
    # The next ticks write the edit again, note it, and embed it.
    vector.until_ready()
    transaction.begin()
    assert get_outbox(rig.portal).count_states()["pending"] == 0
    assert vector.chunk_generation(uid) == vector.document_generation(uid)


@pytest.mark.lancedb
def test_vector_search_answers_while_the_rescan_runs(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.vector import service

    model = FakeEmbeddingProvider(
        model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
    )
    monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
    monkeypatch.setattr(vectorize, "shared_provider", lambda model_id, **kw: model)
    monkeypatch.setattr(service, "shared_provider", lambda model_id, **kw: model)
    monkeypatch.setenv(THREADS_ENV, "2")
    for name in ("alpha", "bravo", "charlie"):
        world.document(name, f"{name} words")
    world.tick_until("ready")
    world.drain()
    ensure_record(world.portal)
    world.portal.portal_registry["collective.lancedb.vector_enabled"] = True
    transaction.commit()
    world.drain(limit=40)
    assert service.search_unavailable_reason(world.portal) is None

    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(60):
        world.worker.tick()
        transaction.begin()
        if manifest.writes_held(world.portal) is None:
            break
    doc = world.portal["bravo"]
    doc.title = "bravo edited"
    doc.reindexObject()
    transaction.commit()
    world.drain(limit=40)
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()

    # One document compared per tick: the rescan spans several ticks.
    monkeypatch.setattr(vectorize, "CURSOR_SCAN", 1)
    world.worker.tick()
    transaction.begin()
    # Spec 11, M4-7: the comparison does not take the table away.
    state = state_of(world.portal)
    assert (state.state, state.scanning) == ("ready", True)
    assert service.search_unavailable_reason(world.portal) is None
    assert world.search("charlie") == ["charlie"]  # keyword search answers
    for _ in range(40):
        if not world.worker.tick():
            break
    transaction.begin()
    state = state_of(world.portal)
    assert (state.state, state.scanning) == ("ready", False)
    assert service.search_unavailable_reason(world.portal) is None


def block_embedding(vector: Vector, how: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make this process unable to embed; returns how to undo it."""
    portal = vector.rig.portal
    if how == "off":
        portal.portal_registry["collective.lancedb.vector_enabled"] = False
        transaction.commit()

        def undo() -> None:
            portal.portal_registry["collective.lancedb.vector_enabled"] = True
            transaction.commit()

    elif how == "no_extra":
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: False)

        def undo() -> None:
            monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)

    else:
        monkeypatch.delenv(THREADS_ENV)

        def undo() -> None:
            monkeypatch.setenv(THREADS_ENV, "2")

    return undo


@pytest.mark.parametrize("when", ["before_pending", "after_pending"])
@pytest.mark.parametrize("how", ["off", "no_extra", "no_threads"])
def test_failed_after_apply_keeps_the_body_owed_past_an_acl_update(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
    how: str,
) -> None:
    # 09-F4, as Codex's probe ran it: the hook fails for body B (before or
    # after it noted the document as pending), the worker undoes its writes
    # and goes on; an ACL-only update follows while embedding is blocked.
    # Once embedding is possible again, B must be embedded: the ACL update
    # must not let the old chunks pass for it.
    from collective.lancedb.indexing.plone import PloneSession

    uid = uid_of(rig, "doc1")
    undo = block_embedding(vector, how, monkeypatch)
    vector.model.calls.clear()
    original = PloneSession.after_apply
    failed: list[bool] = []

    def fail_once(session: Any, backend: Any, batch: Any, result: Any) -> None:
        mine = any(record.uid == uid for record in batch.upserts)
        if mine and not failed and when == "before_pending":
            failed.append(True)
            raise RuntimeError("after_apply failed before noting the body")
        original(session, backend, batch, result)
        if mine and not failed:
            failed.append(True)
            raise RuntimeError("after_apply failed after noting the body")

    monkeypatch.setattr(PloneSession, "after_apply", fail_once)
    edit(rig, "doc1", "BODY_B_AFTER_EDIT")
    rig.tick()
    assert failed
    assert rig.worker.status().last_error == "RuntimeError"
    transaction.begin()
    # A real ACL change: Plone makes allowedRolesAndUsers of the roles with
    # Access contents information on the object.
    rig.portal["doc1"].manage_permission(
        "Access contents information", ("Manager", "Reviewer"), acquire=0
    )
    rig.portal["doc1"].reindexObjectSecurity()
    transaction.commit()
    rig.tick()
    undo()
    vector.until_ready()
    texts = [
        text
        for kind, batch in vector.model.calls
        if kind == "passages"
        for text in batch
    ]
    assert any("BODY_B_AFTER_EDIT" in text for text in texts)
    # Only what the failed batch owed was embedded again: the batch was
    # kept, not replaced by distrusting (and embedding again) every
    # document.
    assert all("BODY_B_AFTER_EDIT" in text for text in texts)
    assert vector.chunk_generation(uid) == vector.document_generation(uid)
    # The chunks carry the changed ACL, not the one before the change.
    assert vector.chunk_acl(uid) == {("Manager", "Reviewer")}


def test_acl_updates_alone_bring_the_chunks_table_to_maintenance(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No body changes, so nothing is embedded: only after_apply's own
    # writes to the chunks table (their ACL) can make it due.
    from collective.lancedb.indexing.plone import PloneSession
    from collective.lancedb.indexing.upkeep import UpkeepSettings

    monkeypatch.setattr(
        PloneSession, "upkeep_settings", lambda self: UpkeepSettings(optimize_writes=3)
    )
    maintained: list[Any] = []
    original = rig.backend.maintain

    def maintain(table: Any, policy: Any, **kwargs: Any) -> Any:
        maintained.append(table)
        return original(table, policy, **kwargs)

    monkeypatch.setattr(rig.backend, "maintain", maintain)
    embedded = vector.embedded()
    for roles in (("Manager",), ("Manager", "Reviewer"), ("Manager",), ("Reviewer",)):
        transaction.begin()
        rig.portal["doc1"].manage_permission(
            "Access contents information", roles, acquire=0
        )
        rig.portal["doc1"].reindexObjectSecurity()
        transaction.commit()
        rig.tick()
    assert vector.embedded() == embedded
    assert vector.chunks in maintained


@pytest.mark.parametrize("path", ["idle", "manual", "restart"])
def test_chunks_table_is_maintained_without_another_chunk_write(
    rig: Rig,  # noqa: F811
    vector: Vector,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    # The chunks table is the site's like its documents table: its time
    # trigger, an administrator's optimize and a restart with many
    # fragments reach it, also with no new write to it (spec 03 r1.11 5.1).
    from collective.lancedb.indexing.plone import PloneSession
    from collective.lancedb.indexing.plone import PloneSiteSource
    from collective.lancedb.indexing.upkeep import UpkeepSettings
    from collective.lancedb.indexing.worker import IndexWorker
    from collective.lancedb.maintenance import actions

    maintained: list[Any] = []
    original = rig.backend.maintain

    def maintain(table: Any, policy: Any, **kwargs: Any) -> Any:
        maintained.append(table)
        return original(table, policy, **kwargs)

    monkeypatch.setattr(rig.backend, "maintain", maintain)
    # An ordinary ACL-only update: after_apply writes the chunks once.
    transaction.begin()
    rig.portal["doc1"].manage_permission(
        "Access contents information", ("Manager",), acquire=0
    )
    rig.portal["doc1"].reindexObjectSecurity()
    transaction.commit()
    rig.tick()
    assert rig.worker.upkeep.seeded(vector.chunks)
    maintained.clear()
    if path == "restart":
        rig.worker.stop()
        # An existing, fragmented chunks table when the process starts.
        rig.backend._tables[vector.chunks].fragments = 200
        rig.worker = IndexWorker(
            rig.db,
            PloneSiteSource(),
            rig.settings,
            backend_for=lambda root: rig.backend,
        )
        assert not rig.worker.upkeep.seeded(vector.chunks)
    elif path == "idle":
        # Past the age trigger, with no further write to any table.
        monkeypatch.setattr(
            PloneSession,
            "upkeep_settings",
            lambda self: UpkeepSettings(optimize_max_age=0),
        )
    else:
        # Nothing is due by rows, writes or age: only the request.
        transaction.begin()
        with use_settings(rig.settings):
            actions.run(rig.portal, "optimize", now=time.time())
        transaction.commit()
    rig.tick(4)
    assert vector.chunks in maintained


@pytest.fixture
def real_rig(functional: Any, tmp_path: Any) -> Any:
    """The rig on a LanceDB directory: what the merges of the chunks table
    really do shows only there."""
    found = Rig(functional, tmp_path)
    (tmp_path / "lance").mkdir()
    found.backend = EmbeddedBackend(tmp_path / "lance")  # type: ignore[assignment]
    for number in range(3):
        api.content.create(
            container=found.portal, type="Document", id=f"doc{number}", title="T"
        )
    transaction.commit()
    found.settle()
    yield found
    found.backend.close()


def test_rollback_gives_the_chunks_of_the_restored_rows_on_lancedb(
    real_rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = real_rig  # noqa: F811
    vector = Vector(rig, monkeypatch)
    vector.switch_on()
    vector.until_ready()
    uid = uid_of(rig, "doc1")
    before_switch = vector.document_generation(uid)
    assert vector.chunk_generation(uid) == before_switch
    rig.start()
    rig.until_switched()
    edit(rig, "doc1", "Edited after the switch")
    vector.until_ready()
    edited = vector.chunk_generation(uid)
    assert edited == vector.document_generation(uid) != before_switch
    transaction.begin()
    with use_settings(rig.settings):
        rebuild.rollback(
            rig.portal, rig.backend, ensure_writer_state(rig.portal), now=time.time()
        )
    transaction.commit()
    assert vector.document_generation(uid) == before_switch
    # The rows taken back are older than the chunks of the edit. The
    # comparison embeds the document again, and its chunks are those of the
    # row that is there now, not the newer ones left from the edit.
    vector.until_ready()
    assert vector.chunk_generation(uid) == before_switch
    for number in (0, 2):
        other = uid_of(rig, f"doc{number}")
        assert vector.chunk_generation(other) == vector.document_generation(other)
