"""ACL-only changes are written as filter updates only when the row's text
is known to be current (spec 03, spec 07 W1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from tests.versions import body_unsettled

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.site import active_table
from plone import api

pytestmark = [
    pytest.mark.plone,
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


def row_of(backend: FakeBackend, portal: Any, uid: str) -> dict[str, Any]:
    (row,) = [
        row for row in backend._tables[active_table(portal)].rows if row["uid"] == uid
    ]
    return row


def test_filter_update_is_not_used_when_body_is_unsettled(
    functional: Any, portal: Any, tmp_path: Path
) -> None:
    backend = FakeBackend()
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    worker = IndexWorker(
        functional["zodbDB"],
        PloneSiteSource(),
        settings,
        backend_for=lambda root: backend,
    )
    document = api.content.create(
        container=portal, type="Document", id="doc", title="Before"
    )
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()
    # The text changes, and writing it fails for good: the job is dead.
    document.title = "After"
    document.reindexObject()
    transaction.commit()
    outbox = get_outbox(portal)
    (work,) = outbox.claim(10, now=10**18)
    assert work.kind == "upsert"
    assert not outbox.retry(work, now=10**18, error="ValueError", max_attempts=1)
    transaction.commit()
    # An ACL-only change now must not widen the ACL of a row with old text.
    api.content.transition(obj=document, transition="publish")
    transaction.commit()
    worker.tick()
    transaction.begin()
    row = row_of(backend, portal, uid)
    assert "Anonymous" in row["allowed_roles_and_users"]
    assert row["title"] == "After"  # the whole row, not a filter update


def writer(functional: Any, tmp_path: Path, backend: FakeBackend) -> IndexWorker:
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    return IndexWorker(
        functional["zodbDB"],
        PloneSiteSource(),
        settings,
        backend_for=lambda root: backend,
    )


def settle(worker: IndexWorker, portal: Any) -> None:
    """Tick until no work waits and the build is over: the rows' text is
    current, and no build page merges into the next jobs."""
    for _ in range(10):
        worker.tick()
        transaction.begin()
        outbox = get_outbox(portal)
        if outbox.count_states()["pending"] == 0 and outbox.build_progress() is None:
            return
    raise AssertionError("the outbox did not drain")


def test_security_update_succeeds_when_text_indexer_raises(
    functional: Any, portal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing import plone as indexing_plone

    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    settle(worker, portal)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("the text cannot be extracted")

    monkeypatch.setattr(indexing_plone, "extract_document", broken)
    # An ACL-only change: a local role, and the security reindex Plone does.
    roles = dict(document.__ac_local_roles__ or {})
    roles["bob"] = ["Reader"]
    document.__ac_local_roles__ = roles
    document.reindexObjectSecurity()
    transaction.commit()
    worker.tick()
    transaction.begin()
    # The ACL reached the row without reading the text.
    assert "user:bob" in row_of(backend, portal, uid)["allowed_roles_and_users"]
    states = get_outbox(portal).count_states()
    assert (states["pending"], states["dead"]) == (0, 0)


def test_security_update_of_deleted_object_becomes_tombstone(
    functional: Any, portal: Any, tmp_path: Path
) -> None:
    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    api.content.create(container=portal, type="Document", id="doc")
    uid = portal["doc"].UID()
    transaction.commit()
    settle(worker, portal)
    # Only an ACL change is queued; the object is gone by the time the
    # worker reads it (removed without the events that would queue a delete).
    get_outbox(portal).add(uid, "security_update", now=0)
    portal._delObject("doc", suppress_events=True)
    transaction.commit()
    worker.tick()
    transaction.begin()
    state = backend.row_states(active_table(portal), [uid])[uid]
    assert state.is_deleted
    assert get_outbox(portal).count_states()["pending"] == 0


def test_effective_change_alone_is_a_filter_update(
    functional: Any, portal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from DateTime import DateTime

    from collective.lancedb.indexing import plone as indexing_plone

    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    settle(worker, portal)
    assert row_of(backend, portal, uid)["effective"] is None

    def text_read(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an effective date change must not read the text")

    monkeypatch.setattr(indexing_plone, "extract_document", text_read)
    document.setEffectiveDate(DateTime("2030/01/02 03:04:05 UTC"))
    document.reindexObject(idxs=["effective", "effectiveRange"])
    transaction.commit()
    outbox = get_outbox(portal)
    assert [
        job["kind"] for job in outbox.jobs.values() if job["state"] == "pending"
    ] == ["security_update"]
    worker.tick()
    transaction.begin()
    effective = row_of(backend, portal, uid)["effective"]
    assert effective is not None and effective.year == 2030
    assert get_outbox(portal).count_states()["pending"] == 0


def test_folder_security_change_enqueues_children_as_security_updates(
    functional: Any, portal: Any, tmp_path: Path
) -> None:
    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    folder = api.content.create(container=portal, type="Folder", id="folder")
    children = [
        api.content.create(container=folder, type="Document", id=f"doc{n}")
        for n in range(3)
    ]
    transaction.commit()
    settle(worker, portal)
    roles = dict(folder.__ac_local_roles__ or {})
    roles["bob"] = ["Reader"]
    folder.__ac_local_roles__ = roles
    folder.reindexObjectSecurity()
    transaction.commit()
    outbox = get_outbox(portal)
    queued = {
        job["uid"]: job["kind"]
        for job in outbox.jobs.values()
        if job["state"] == "pending"
    }
    for child in children:
        assert queued[child.UID()] == "security_update"
    assert set(queued.values()) == {"security_update"}
    settle(worker, portal)
    for child in children:
        assert (
            "user:bob"
            in row_of(backend, portal, child.UID())["allowed_roles_and_users"]
        )


def test_security_update_after_dead_upsert_leaves_a_row_no_search_uses(
    functional: Any, portal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing import plone as indexing_plone

    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    settle(worker, portal)
    # The text changes and cannot be written: the upsert dies.
    document.title = "After"
    document.reindexObject()
    transaction.commit()
    outbox = get_outbox(portal)
    (work,) = outbox.claim(10, now=10**18)
    assert not outbox.retry(work, now=10**18, error="ValueError", max_attempts=1)
    transaction.commit()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("the text still cannot be extracted")

    monkeypatch.setattr(indexing_plone, "extract_document", broken)
    roles = dict(document.__ac_local_roles__ or {})
    roles["bob"] = ["Reader"]
    document.__ac_local_roles__ = roles
    document.reindexObjectSecurity()
    transaction.commit()
    worker.tick()
    transaction.begin()
    # The ACL change may reach the row of the older text, but that row
    # holds an older body version than the document's: no search uses it
    # (spec 11, R0).
    row = row_of(backend, portal, uid)
    assert row["body_version"] != get_outbox(portal).body_versions[uid]
    assert body_unsettled(get_outbox(portal), [uid]) == frozenset({uid})


def test_security_reindex_does_not_call_searchable_text(
    functional: Any, portal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing import plone as indexing_plone

    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    document = api.content.create(container=portal, type="Document", id="doc")
    transaction.commit()
    settle(worker, portal)
    read: list[str] = []
    value = indexing_plone._value

    def counting(wrapper: Any, name: str) -> Any:
        read.append(name)
        return value(wrapper, name)

    monkeypatch.setattr(indexing_plone, "_value", counting)
    roles = dict(document.__ac_local_roles__ or {})
    roles["bob"] = ["Reader"]
    document.__ac_local_roles__ = roles
    document.reindexObjectSecurity()
    transaction.commit()
    settle(worker, portal)
    assert "allowedRolesAndUsers" in read
    assert "SearchableText" not in read
    document.title = "Edited"  # the control: a text change reads it
    document.reindexObject()
    transaction.commit()
    settle(worker, portal)
    assert "SearchableText" in read


def test_security_update_of_missing_row_is_completed(
    functional: Any, portal: Any, tmp_path: Path
) -> None:
    backend = FakeBackend()
    worker = writer(functional, tmp_path, backend)
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    settle(worker, portal)
    table = backend._tables[active_table(portal)]
    table.rows = [row for row in table.rows if row["uid"] != uid]  # row gone
    roles = dict(document.__ac_local_roles__ or {})
    roles["bob"] = ["Reader"]
    document.__ac_local_roles__ = roles
    document.reindexObjectSecurity()
    transaction.commit()
    worker.tick()
    transaction.begin()
    states = get_outbox(portal).count_states()
    assert (states["pending"], states["dead"]) == (0, 0)  # done, not retried
    assert worker.status().skipped_missing == 1
    assert backend.row_states(active_table(portal), [uid]) == {}
