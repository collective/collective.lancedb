"""The worker with real Plone content (functional layer, fake backend)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import transaction
from DateTime import DateTime
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from tests.versions import ANY_ROW

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.plone import resolve_object
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    # Plone's own templates call a deprecated helper while content is made.
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def portal(functional: Any) -> Any:
    login(functional["app"], SITE_OWNER_NAME)
    portal = functional["portal"]
    workflow = portal.portal_workflow
    workflow.setChainForPortalTypes(("Document",), ("simple_publication_workflow",))
    return portal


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
    )


def texts(backend: FakeBackend, portal: Any, *uids: str) -> dict[str, Any]:
    table = active_table(portal)
    if not backend.table_exists(table):
        return {}
    predicate = Predicate(
        site_id=site_id_of(portal), acl=UNRESTRICTED, dates=ANY_TIME, uids=uids
    )
    found: dict[str, Any] = backend.fetch_texts(table, predicate, current=ANY_ROW)
    return found


def state(backend: FakeBackend, portal: Any, uid: str) -> Any:
    return backend.row_states(active_table(portal), [uid]).get(uid)


def test_edit_reaches_backend(portal: Any, worker: IndexWorker, backend: Any) -> None:
    document = api.content.create(
        container=portal, type="Document", id="doc", title="Hello world"
    )
    uid = document.UID()
    transaction.commit()
    assert worker.tick()
    assert texts(backend, portal, uid)[uid].title == "Hello world"
    assert "Hello world" in texts(backend, portal, uid)[uid].body


def test_deleted_object_becomes_tombstone(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    api.content.delete(obj=portal["doc"])
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    assert state(backend, portal, uid).is_deleted


def test_stale_catalog_entry_becomes_tombstone(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    # The object goes without the catalog hearing of it.
    portal._delObject("doc", suppress_events=True)
    from collective.lancedb.indexing.outbox import get_outbox

    get_outbox(portal).add(uid, "upsert", now=time.time_ns() // 1000)
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    assert state(backend, portal, uid).is_deleted


def test_resolve_does_not_return_an_acquired_namesake(portal: Any) -> None:
    assert resolve_object(portal, portal.UID()) == portal
    assert resolve_object(portal, "no-such-uid") is None
    folder = api.content.create(container=portal, type="Folder", id="folder")
    document = api.content.create(container=folder, type="Document", id="doc")
    assert resolve_object(portal, document.UID()) == document
    # Acquisition finds portal.folder.doc through portal.doc's absence too;
    # the uid check makes sure only the object itself is returned.
    assert resolve_object(portal, folder.UID()) == folder


def test_dates_are_called_not_passed(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    document.setEffectiveDate(DateTime("2026/03/01 12:00:00 UTC"))
    document.setExpirationDate(DateTime("2027/03/01 12:00:00 UTC"))
    document.reindexObject()
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    table = active_table(portal)
    rows = [row for row in backend._tables[table].rows if row["uid"] == uid]
    assert rows[0]["effective"] == datetime(2026, 3, 1, 12, tzinfo=UTC)
    assert rows[0]["expires"] == datetime(2027, 3, 1, 12, tzinfo=UTC)


def test_floor_and_ceiling_dates_become_null(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    table = active_table(portal)
    rows = [row for row in backend._tables[table].rows if row["uid"] == uid]
    assert rows[0]["effective"] is None
    assert rows[0]["expires"] is None


def test_private_content_is_extracted_without_a_user(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(
        container=portal, type="Document", id="doc", title="Private"
    )
    assert api.content.get_state(document) == "private"
    uid = document.UID()
    transaction.commit()
    from plone.app.testing import logout

    logout()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    text = texts(backend, portal, uid)[uid]
    assert text.title == "Private"
    table = active_table(portal)
    (row,) = [row for row in backend._tables[table].rows if row["uid"] == uid]
    assert "Anonymous" not in row["allowed_roles_and_users"]


def test_security_reindex_writes_only_filters(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    document = api.content.create(
        container=portal, type="Document", id="doc", title="Before"
    )
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    api.content.transition(obj=document, transition="publish")
    transaction.commit()
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    table = active_table(portal)
    (row,) = [row for row in backend._tables[table].rows if row["uid"] == uid]
    assert "Anonymous" in row["allowed_roles_and_users"]
    assert row["title"] == "Before"


def test_session_sets_the_site_hook(functional: Any, portal: Any) -> None:
    from zope.component.hooks import getSite

    source = PloneSiteSource()
    connection = functional["zodbDB"].open()
    try:
        (site_id,) = source.site_ids(connection)
        with source.open(connection, site_id) as session:
            assert getSite() is session.site
            assert session.site_id == site_id_of(portal)
        assert getSite() is not session.site
    finally:
        connection.close()


def test_build_cursor_reads_uid_index(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    from zope.component import getGlobalSiteManager

    from collective.lancedb.indexing.events import IBuildFinished
    from collective.lancedb.indexing.outbox import get_outbox

    created = [
        api.content.create(container=portal, type="Document", id=f"doc{n}")
        for n in range(4)
    ]
    transaction.commit()
    worker.tick()  # the edits themselves
    transaction.begin()
    get_outbox(portal).request_build(now=time.time_ns() // 1000)
    transaction.commit()
    finished: list[str] = []
    registry = getGlobalSiteManager()

    def collect(event: Any) -> None:
        finished.append(event.site_id)

    registry.registerHandler(collect, (IBuildFinished,))
    try:
        for _ in range(3):
            worker.tick()
    finally:
        registry.unregisterHandler(collect, (IBuildFinished,))
    transaction.begin()
    assert get_outbox(portal).build_progress() is None
    assert finished == [site_id_of(portal)]
    uids = {document.UID() for document in created} | {portal.UID()}
    rows = backend.row_states(active_table(portal), sorted(uids))
    assert {document.UID() for document in created} <= set(rows)


def test_session_restores_the_previous_security_manager(
    functional: Any, portal: Any
) -> None:
    from AccessControl.SecurityManagement import getSecurityManager

    before = getSecurityManager().getUser().getId()
    source = PloneSiteSource()
    connection = functional["zodbDB"].open()
    try:
        (site_id,) = source.site_ids(connection)
        with source.open(connection, site_id):
            # Inside, the system user reads every document.
            assert getSecurityManager().getUser().getId() != before
        assert getSecurityManager().getUser().getId() == before
    finally:
        connection.close()


def test_resolve_checks_the_uid_of_the_object_at_the_path(portal: Any) -> None:
    from plone.uuid.interfaces import IMutableUUID
    from Products.CMFCore.indexing import processQueue

    document = api.content.create(container=portal, type="Document", id="doc")
    old = document.UID()
    processQueue()  # the catalog knows the old uid at this path
    # Another object now stands at the cataloged path (the catalog was not
    # told): the path alone must not resolve the old uid to it.
    IMutableUUID(document).set("another-uid")
    assert resolve_object(portal, old) is None


def test_filter_extraction_does_not_run_the_text_indexer(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing import plone as module

    document = api.content.create(container=portal, type="Document", id="doc")
    read: list[str] = []
    original = module._value

    def recording(wrapper: Any, name: str) -> Any:
        read.append(name)
        return original(wrapper, name)

    monkeypatch.setattr(module, "_value", recording)
    module.extract_filter_columns(document, portal.portal_catalog)
    assert read and "SearchableText" not in read


def test_requests_reach_the_worker_through_the_site(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.maintenance import requests

    api.content.create(container=portal, type="Document", id="doc", title="T")
    requests.request(portal, "scan_duplicates", now=1.0)
    transaction.commit()
    assert manifest.writes_held(portal) is None
    worker.tick()
    transaction.begin()  # a new request sees what the worker committed
    assert requests.pending(portal) == {}
    result = requests.last_result(portal)
    assert result is not None
    assert (result["action"], result["ok"], result["detail"]) == (
        "scan_duplicates",
        True,
        "scheduled",
    )
    assert worker.status().last_duplicate_scan is not None


# -- after_commit, drop_unused and the saved settings (spec 02 15, spec 08) ----


def plone_session(functional: Any, portal: Any) -> Any:
    """The worker's session for the portal, on the test's connection."""
    from contextlib import ExitStack

    stack = ExitStack()
    session = stack.enter_context(
        PloneSiteSource().open(portal._p_jar, site_id_of(portal))
    )
    return session, stack


def fixed_keepalive(may_continue: bool) -> Any:
    @contextmanager
    def keepalive() -> Iterator[Any]:
        class Keep:
            def may_continue(self) -> bool:
                return may_continue

        yield Keep()

    return keepalive


def run_after_commit(
    functional: Any,
    portal: Any,
    backend: Any,
    *,
    lease_ok: bool = True,
    may_continue: bool = True,
) -> None:
    session, stack = plone_session(functional, portal)
    with stack:
        session.after_commit(
            backend,
            session.state,
            now=1.0,
            lease_ok=lambda: lease_ok,
            keepalive=fixed_keepalive(may_continue),
            requested=frozenset({"drop_unused"}),
        )


def test_done_requested_is_recorded_as_done(
    functional: Any, portal: Any, backend: Any
) -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import requests

    unused = documents_table_name(site_id_of(portal), seq=9)
    backend.ensure_table(unused)
    run_after_commit(functional, portal, backend)
    assert not backend.table_exists(unused)
    result = requests.results(portal)["drop_unused"]
    assert (result["ok"], result["detail"]) == (True, requests.DONE)


def test_failed_requested_records_the_exception_type_name_only(
    functional: Any, portal: Any, backend: Any
) -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import requests

    unused = documents_table_name(site_id_of(portal), seq=9)
    backend.ensure_table(unused)

    def refuse(table: Any) -> None:
        raise RuntimeError("refused for /some/private/path")

    backend.drop_table = refuse
    run_after_commit(functional, portal, backend)
    result = requests.results(portal)["drop_unused"]
    assert (result["ok"], result["detail"]) == (False, "RuntimeError")


def test_interrupted_requested_is_recorded_and_not_passed_again(
    functional: Any, portal: Any, worker: IndexWorker, backend: Any
) -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import requests

    unused = documents_table_name(site_id_of(portal), seq=9)
    backend.ensure_table(unused)
    run_after_commit(functional, portal, backend, lease_ok=False)
    result = requests.results(portal)["drop_unused"]
    assert (result["ok"], result["detail"]) == (False, requests.INTERRUPTED)
    transaction.commit()
    worker.tick()  # the request was taken once: nothing is run again
    assert backend.table_exists(unused)


def test_drop_unused_stops_when_the_keepalive_says_so(
    functional: Any, portal: Any, backend: Any
) -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import requests

    unused = documents_table_name(site_id_of(portal), seq=9)
    backend.ensure_table(unused)
    run_after_commit(functional, portal, backend, may_continue=False)
    result = requests.results(portal)["drop_unused"]
    assert (result["ok"], result["detail"]) == (False, requests.INTERRUPTED)
    assert backend.table_exists(unused)


def test_drop_unused_from_request_to_dropped_tables(
    portal: Any, worker: IndexWorker, backend: Any
) -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.maintenance import requests

    api.content.create(container=portal, type="Document", id="doc", title="T")
    transaction.commit()
    worker.tick()
    transaction.begin()
    manifest.record_first_build(portal)
    manifest.record_switch(portal, manifest.allocate_seq(portal), now=1.0)
    active, previous = manifest.active_table(portal), manifest.previous_table(portal)
    assert previous is not None and previous != active
    unused = documents_table_name(site_id_of(portal), seq=9)
    for table in (active, previous, unused):
        backend.ensure_table(table)
    requests.request(portal, "drop_unused", now=2.0)
    transaction.commit()
    worker.tick()
    transaction.begin()
    assert not backend.table_exists(unused)
    assert backend.table_exists(active) and backend.table_exists(previous)
    result = requests.last_result(portal)
    assert result is not None
    assert (result["action"], result["ok"], result["detail"]) == (
        "drop_unused",
        True,
        "done",
    )
    assert requests.pending(portal) == {}


def test_saved_settings_reach_the_worker(functional: Any, portal: Any) -> None:
    api.portal.set_registry_record("collective.lancedb.optimize_rows", 250)
    api.portal.set_registry_record("collective.lancedb.retention_seconds", 1200)
    session, stack = plone_session(functional, portal)
    with stack:
        settings = session.upkeep_settings()
    assert (settings.optimize_rows, settings.retention_seconds) == (250, 1200)


# -- the mark that a table exists (spec 02 3.6, spec 06a) ---------------------


@contextmanager
def plone_session_of(portal: Any) -> Iterator[Any]:
    with PloneSiteSource().open(portal._p_jar, site_id_of(portal)) as session:
        yield session


def test_mark_table_created_writes_nothing_when_already_true(
    portal: Any, worker: IndexWorker
) -> None:
    from collective.lancedb.catalog import build
    from collective.lancedb.catalog import build_store

    api.content.create(container=portal, type="Document", id="doc", title="T")
    transaction.commit()
    worker.tick()
    transaction.begin()
    marker = build_store.load(portal)
    assert marker is not None and marker.table_created
    build.mark_table_created(portal)
    # Called in every writing tick: nothing to commit, nothing to conflict.
    assert portal._p_jar._registered_objects == []


def test_on_table_created_writes_nothing_when_the_mark_is_already_set(
    portal: Any, worker: IndexWorker
) -> None:
    api.content.create(container=portal, type="Document", id="doc", title="T")
    transaction.commit()
    worker.tick()
    transaction.begin()
    with plone_session_of(portal) as session:
        session.on_table_created()
        assert portal._p_jar._registered_objects == []


def test_recreated_mark_is_set_again_on_the_next_writing_tick(
    portal: Any, worker: IndexWorker
) -> None:
    from collective.lancedb.catalog import build_state
    from collective.lancedb.catalog import build_store

    document = api.content.create(container=portal, type="Document", id="doc")
    transaction.commit()
    worker.tick()
    transaction.begin()
    # The add-on installed again: a new marker, the table still there.
    build_store.save(portal, build_state.initial())
    document.title = "Edited"
    document.reindexObject()
    transaction.commit()
    worker.tick()
    transaction.begin()
    marker = build_store.load(portal)
    assert marker is not None and marker.table_created
