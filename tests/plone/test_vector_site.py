"""The vector side on a real site: its settings, its record, its ticks."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from zope.interface import Invalid

from collective.lancedb import reasons
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.interfaces import ILanceDBSettings
from collective.lancedb.interfaces import valid_vector_model
from collective.lancedb.maintenance import requests
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import KEY
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import remove_record
from collective.lancedb.vector.state import state_of

pytestmark = pytest.mark.plone

NOW = datetime(2026, 4, 11, tzinfo=UTC)
PUBLIC = FilterColumns(("Anonymous",), None, None)
PREFIX = "collective.lancedb"


def gen(number: int) -> str:
    return f"{number:016x}"


class Keep:
    def may_continue(self) -> bool:
        return True


@contextmanager
def keepalive() -> Any:
    yield Keep()


class Site:
    """A portal with a fake backend and a fake model behind the real
    settings, annotations and writer state."""

    def __init__(
        self, portal: Any, monkeypatch: pytest.MonkeyPatch, *, record: bool = True
    ) -> None:
        self.portal = portal
        if record:
            # What the add-on's install does.
            ensure_record(portal)
        else:
            remove_record(portal)
        self.site_id = site_id_of(portal)
        self.documents = active_table(portal)
        self.chunks = chunks_table_name(self.site_id)
        self.backend = FakeBackend()
        self.backend.ensure_table(self.documents)
        self.model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
        )
        self.asked: list[tuple[str, bool]] = []
        self.installed = True
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: self.installed)
        monkeypatch.setattr(vectorize, "shared_provider", self._provider)
        monkeypatch.setenv(THREADS_ENV, "2")
        self.lease = True
        self.now = 1000.0

    def _provider(self, model_id: str, *, allow_download: bool) -> Any:
        self.asked.append((model_id, allow_download))
        return self.model

    def setting(self, name: str, value: Any) -> None:
        self.portal.portal_registry[f"{PREFIX}.{name}"] = value

    def write(self, *items: Any) -> None:
        batch = WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
            indexed_at=NOW,
        )
        result = self.backend.apply(self.documents, batch)
        vectorize.after_apply(self.portal, self.backend, batch, result)

    def doc(self, uid: str, generation: int = 1, body: str = "some words") -> Any:
        return DocumentRecord(
            self.site_id, uid, gen(generation), "t", None, body, PUBLIC
        )

    def tick(self) -> Any:
        self.now += 1.0
        return vectorize.tick(
            self.portal,
            self.backend,
            now=self.now,
            clock=lambda: 0.0,
            lease_ok=lambda: self.lease,
            keepalive=keepalive,
        )


@pytest.fixture
def site(integration: Any, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(integration["portal"], monkeypatch)


# -- settings ---------------------------------------------------------------------


def test_settings_are_in_the_registry_with_their_defaults(integration: Any) -> None:
    registry = integration["portal"].portal_registry
    assert registry[f"{PREFIX}.vector_enabled"] is False
    assert registry[f"{PREFIX}.vector_model"] == DEFAULT_MODEL
    assert ILanceDBSettings["vector_enabled"].default is False
    assert ILanceDBSettings["vector_model"].default == "intfloat/multilingual-e5-small"


def test_unknown_model_cannot_be_saved(integration: Any) -> None:
    registry = integration["portal"].portal_registry
    with pytest.raises(Invalid) as caught:
        valid_vector_model("no/such-model")
    assert "no/such-model" in str(caught.value)
    # The settings form validates with the schema's field.
    with pytest.raises(Invalid) as refused:
        ILanceDBSettings["vector_model"].validate("no/such-model")
    assert "no/such-model" in str(refused.value)
    ILanceDBSettings["vector_model"].validate(DEFAULT_MODEL)
    assert registry[f"{PREFIX}.vector_model"] == DEFAULT_MODEL
    # The spelling counts: the same model under another name would be
    # another model in the record of what was embedded.
    with pytest.raises(Invalid) as hint:
        valid_vector_model(DEFAULT_MODEL.upper())
    assert DEFAULT_MODEL in str(hint.value)
    assert valid_vector_model(DEFAULT_MODEL) is True


def test_model_written_past_the_form_is_not_embedded_with(site: Site) -> None:
    # The registry does not keep the field's check: a value written to it
    # directly is caught where it is used.
    site.setting("vector_enabled", True)
    site.setting("vector_model", "no/such-model")
    site.write(site.doc("a"))
    report = site.tick()
    assert report.unavailable == reasons.EMBEDDING_UNAVAILABLE
    assert site.asked == []
    assert not site.backend.table_exists(site.chunks)
    assert vectorize.preload_site(site.portal) is False


# -- a site that never turned vector search on --------------------------------------


def test_site_with_vector_search_off_stays_absent(site: Site) -> None:
    from zope.annotation.interfaces import IAnnotations

    # An installed site has the record, also with vector search off; while
    # it is off, neither a write nor a tick changes anything in it.
    record = IAnnotations(site.portal)[KEY]
    before = {
        key: dict(value) if key in ("pending", "failed") else value
        for key, value in record.items()
    }
    record._p_changed = False
    site.write(site.doc("a"))
    report = site.tick()
    assert {
        key: dict(value) if key in ("pending", "failed") else value
        for key, value in record.items()
    } == before
    assert not record._p_changed
    assert not report.progressed
    assert report.unavailable == reasons.VECTOR_DISABLED
    state = state_of(site.portal)
    assert state is not None
    assert (state.state, len(state.pending)) == ("absent", 0)
    assert not site.backend.table_exists(site.chunks)
    assert site.asked == []


# -- turned on --------------------------------------------------------------------


def test_enabling_embeds_existing_documents_by_cursor(site: Site) -> None:
    site.write(site.doc("a"), site.doc("b"))
    site.setting("vector_enabled", True)
    report = site.tick()
    assert report.state_changed
    assert report.done == 2
    state = state_of(site.portal)
    assert state is not None
    assert state.state == "ready"
    assert state.contract is not None
    assert (state.contract.model_id, state.contract.dimension) == (DEFAULT_MODEL, 384)
    assert site.backend.count_chunks(site.chunks) == 2
    assert report.written == {site.chunks: 2}
    # The worker's provider may download; it is asked for the saved model.
    assert site.asked == [(DEFAULT_MODEL, True)]


def test_edit_is_embedded_after_upsert(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.tick()
    site.write(site.doc("a", 1, "first body"))
    state = state_of(site.portal)
    assert state is not None
    assert dict(state.pending) == {"a": 0}
    assert site.tick().done == 1
    assert site.model.calls[-1] == ("passages", ("first body",))
    assert len(state.pending) == 0


def test_delete_removes_chunks_and_acl_update_does_not_embed(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    calls = len(site.model.calls)
    site.write(
        Tombstone(site.site_id, "a", gen(2)),
        FilterUpdate(site.site_id, "b", gen(2), FilterColumns(("Editor",), None, None)),
    )
    assert site.backend.chunk_generations(site.chunks, ["a", "b"]) == {"b": gen(2)}
    assert not site.tick().progressed
    assert len(site.model.calls) == calls


def test_disable_then_enable_embeds_the_backlog(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.tick()
    site.setting("vector_enabled", False)
    site.write(site.doc("a", 2, "the second body"))
    report = site.tick()
    assert report.unavailable == reasons.VECTOR_DISABLED
    state = state_of(site.portal)
    assert state is not None and dict(state.pending) == {"a": 0}
    site.setting("vector_enabled", True)
    report = site.tick()
    assert (report.done, report.state_changed) == (1, False)
    assert site.model.calls[-1] == ("passages", ("the second body",))


@pytest.mark.parametrize("missing", ["library", "threads", "bad threads"])
def test_tick_reports_what_keeps_it_from_embedding(
    site: Site, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    site.setting("vector_enabled", True)
    if missing == "library":
        site.installed = False
    elif missing == "threads":
        monkeypatch.delenv(THREADS_ENV)
    else:
        monkeypatch.setenv(THREADS_ENV, "many")
    report = site.tick()
    expected = (
        reasons.VECTOR_NOT_INSTALLED
        if missing == "library"
        else reasons.EMBEDDING_UNAVAILABLE
    )
    assert report.unavailable == expected
    assert not report.progressed
    # No provider is asked for when nothing can be embedded.
    assert site.asked == []
    state = state_of(site.portal)
    assert state is not None and state.state == "absent"


def test_held_site_does_nothing(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    from collective.lancedb.maintenance import manifest

    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    monkeypatch.setattr(manifest, "writes_held", lambda portal: "rebuild")
    report = site.tick()
    assert not report.progressed and report.unavailable is None
    assert not site.backend.table_exists(site.chunks)


def test_raised_writer_epoch_is_seen_by_the_next_tick(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"
    # A rollback raises the writer's epoch; nothing else is called.
    ensure_writer_state(site.portal).bump_epoch()
    assert not state.missed
    report = site.tick()
    assert report.state_changed
    assert report.skipped == 2
    assert state.epoch_seen == ensure_writer_state(site.portal).epoch


# -- the actions --------------------------------------------------------------------


def test_retry_failed_moves_the_uids_back(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.tick()
    state = state_of(site.portal)
    assert state is not None
    state.note_failure("a", "embedding_failed", limit=1)
    assert vectorize.retry_failed(site.portal) == 1
    assert dict(state.pending) == {"a": 0}
    assert len(state.failed) == 0


def test_retry_failed_with_nothing_failed(site: Site) -> None:
    assert vectorize.retry_failed(site.portal) == 0


def test_vector_rebuild_resets_and_reembeds(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    # The first transaction only writes the record.
    assert vectorize.request_rebuild(site.portal) == (True, "scheduled")
    state = state_of(site.portal)
    assert state is not None and state.reset_pending
    assert site.backend.count_chunks(site.chunks) == 2
    # The next tick, in the next transaction, empties the table and says so.
    report = site.tick()
    assert report.rebuild_step == (True, "done")
    assert report.state_changed and report.progressed
    assert site.backend.count_chunks(site.chunks) == 0
    assert not state.reset_pending
    # The ticks after it embed everything again, and report no step.
    report = site.tick()
    assert (report.done, report.rebuild_step) == (2, None)
    assert state.state == "ready"


def test_tick_writes_no_result_itself(site: Site) -> None:
    # Recording the result of a request is the session's part alone.
    site.setting("vector_enabled", True)
    site.tick()
    vectorize.request_rebuild(site.portal)
    assert site.tick().rebuild_step == (True, "done")
    assert "vector_rebuild" not in requests.results(site.portal)


def test_vector_rebuild_is_refused_when_turned_off(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.tick()
    site.setting("vector_enabled", False)
    assert vectorize.request_rebuild(site.portal) == (False, reasons.VECTOR_DISABLED)
    state = state_of(site.portal)
    assert state is not None and not state.reset_pending
    assert site.backend.count_chunks(site.chunks) == 1


def test_waiting_second_step_reports_its_reason_once(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.tick()
    ok, detail = vectorize.request_rebuild(site.portal)
    # The session records the first step's result, as for every request.
    requests.record_result(
        site.portal, "vector_rebuild", ok=ok, detail=detail, now=site.now
    )
    # The lease moved to a process that cannot embed.
    site.installed = False
    waiting = (False, reasons.VECTOR_NOT_INSTALLED)
    report = site.tick()
    assert report.rebuild_step == waiting
    assert report.unavailable == reasons.VECTOR_NOT_INSTALLED
    assert not report.progressed
    assert site.backend.count_chunks(site.chunks) == 1
    # Until the session has recorded it, it is reported again ...
    assert site.tick().rebuild_step == waiting
    requests.record_result(
        site.portal, "vector_rebuild", ok=False, detail=waiting[1], now=site.now
    )
    # ... and then no more: the same result is not written tick after tick.
    report = site.tick()
    assert report.rebuild_step is None
    assert report.unavailable == reasons.VECTOR_NOT_INSTALLED
    site.installed = True
    assert site.tick().rebuild_step == (True, "done")


def test_second_step_waits_for_the_lease(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.tick()
    vectorize.request_rebuild(site.portal)
    site.lease = False
    report = site.tick()
    assert report.rebuild_step is None and not report.progressed
    assert site.backend.count_chunks(site.chunks) == 1
    site.lease = True
    assert site.tick().rebuild_step == (True, "done")


# -- a site without the record (the add-on's install makes it) -----------------------


def test_nothing_happens_without_the_record(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zope.annotation.interfaces import IAnnotations

    bare = Site(integration["portal"], monkeypatch, record=False)
    bare.setting("vector_enabled", True)
    bare.write(bare.doc("a"))
    report = bare.tick()
    assert not report.progressed
    assert (report.unavailable, report.rebuild_step) == (None, None)
    assert vectorize.request_rebuild(bare.portal) == (False, "no_record")
    assert vectorize.retry_failed(bare.portal) == 0
    # Neither a tick nor a request brings the record back to life.
    assert KEY not in IAnnotations(bare.portal)
    assert state_of(bare.portal) is None
    assert not bare.backend.table_exists(bare.chunks)
    assert bare.asked == []


def test_install_makes_the_record_and_uninstall_removes_it(integration: Any) -> None:
    from zope.annotation.interfaces import IAnnotations

    portal = integration["portal"]
    annotations = IAnnotations(portal)
    annotations.pop(KEY, None)
    state = ensure_record(portal)
    assert state.state == "absent"
    assert KEY in annotations
    # Asked again, the record and what it holds stay.
    state.add_pending("a")
    assert dict(ensure_record(portal).pending) == {"a": 0}
    assert remove_record(portal) is True
    assert KEY not in annotations
    assert remove_record(portal) is False


# -- preloading the model -------------------------------------------------------------


def test_preload_asks_only_for_sites_that_can_embed(site: Site) -> None:
    assert vectorize.preload_site(site.portal) is False
    assert site.asked == []
    site.setting("vector_enabled", True)
    assert vectorize.preload_site(site.portal) is True
    assert site.asked == [(DEFAULT_MODEL, True)]
    assert site.model.preloads == 1
    site.installed = False
    assert vectorize.preload_site(site.portal) is False
    assert site.model.preloads == 1


def test_preload_if_enabled_goes_through_the_sites(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def preload(portal: Any) -> bool:
        seen.append(site_id_of(portal))
        return True

    monkeypatch.setattr(vectorize, "preload_site", preload)
    db = site.portal._p_jar.db()
    # In a connection of its own, as the worker's thread calls it.
    assert vectorize.preload_if_enabled(db) == 1
    assert seen == [site.site_id]
    monkeypatch.setattr(vectorize, "preload_site", lambda portal: False)
    assert vectorize.preload_if_enabled(db) == 0


# -- an error in after_apply that the worker caught ------------------------------------


def test_mark_missed_starts_a_rescan_with_the_next_tick(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"
    # A document changed, and the hook that should have noted it failed:
    # the worker rolled the hook's writes back and says so.
    site.backend.apply(
        site.documents,
        WriteBatch(upserts=(site.doc("a", 2, "the newer body"),), indexed_at=NOW),
    )
    tables = site.backend.list_tables()
    versions = [site.backend.refresh(table) for table in tables]
    vectorize.mark_missed(site.portal, RuntimeError("the hook broke"))
    assert state.missed
    assert (state.after_apply_failures, state.last_error) == (1, "RuntimeError")
    # Only the record was written: no table was touched.
    assert site.backend.list_tables() == tables
    assert [site.backend.refresh(table) for table in tables] == versions
    report = site.tick()
    assert report.state_changed
    assert (report.done, report.skipped) == (1, 1)
    assert site.model.calls[-1] == ("passages", ("the newer body",))
    assert not state.missed
    assert state.state == "ready"
    # A second error counts again; a name is taken as it is.
    vectorize.mark_missed(site.portal, "TableMissing")
    assert (state.after_apply_failures, state.last_error) == (2, "TableMissing")


def test_mark_missed_without_the_record_does_nothing(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = Site(integration["portal"], monkeypatch, record=False)
    vectorize.mark_missed(bare.portal, RuntimeError("broken"))
    assert state_of(bare.portal) is None


def test_mark_missed_on_a_site_without_chunks_starts_no_scan(site: Site) -> None:
    vectorize.mark_missed(site.portal, RuntimeError("broken"))
    state = state_of(site.portal)
    assert state is not None
    # Counted for the status page; with no chunks there is nothing to scan.
    assert (state.after_apply_failures, state.state) == (1, "absent")
    report = site.tick()
    assert report.unavailable == reasons.VECTOR_DISABLED
    assert state.state == "absent"
