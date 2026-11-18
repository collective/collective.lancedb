"""Edits made while vector search is off reach the vectors through the
worker's hook (spec 09-F1, recommendation R2 of the evidence review).

On, ready; off; the text of a document changes, then its permissions only;
the worker ticks: the document waits to be embedded and its old vectors
are gone (they would carry the old text and the old permissions). On again:
the worker embeds the new text, with the generation of the documents table
and its permissions.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from tests.plone.test_rebuild_worker import Rig
from tests.plone.test_rebuild_worker import rig  # noqa: F401
from tests.plone.test_vector_worker_flow import Vector
from tests.plone.test_vector_worker_flow import vector  # noqa: F401

from collective.lancedb.vector.state import state_of

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def switch(rig: Rig, on: bool) -> None:  # noqa: F811
    rig.portal.portal_registry["collective.lancedb.vector_enabled"] = on
    transaction.commit()


def passages(vector: Vector) -> list[str]:  # noqa: F811
    return [
        text
        for kind, texts in vector.model.calls
        if kind == "passages"
        for text in texts
    ]


def chunk_acl(rig: Rig, vector: Vector, uid: str) -> set[tuple[str, ...]]:  # noqa: F811
    rows = rig.backend._tables[vector.chunks].rows
    return {tuple(row["allowed_roles_and_users"]) for row in rows if row["uid"] == uid}


def document_acl(rig: Rig, uid: str) -> tuple[str, ...]:  # noqa: F811
    """The permissions the worker wrote to the documents table."""
    from collective.lancedb.maintenance import manifest

    table = manifest.active_table(rig.portal)
    (row,) = [r for r in rig.backend._tables[table].rows if r["uid"] == uid]
    return tuple(row["allowed_roles_and_users"])


def catalog_acl(rig: Rig, uid: str) -> tuple[str, ...]:  # noqa: F811
    """What the catalog indexed in allowedRolesAndUsers (sorted)."""
    catalog = rig.portal.portal_catalog
    (brain,) = catalog.unrestrictedSearchResults(UID=uid)
    data = catalog.getIndexDataForRID(brain.getRID())["allowedRolesAndUsers"]
    return tuple(sorted(data))


def restrict(doc: Any) -> None:
    """Take the document away from anonymous users: Plone indexes the roles
    of "Access contents information" (not "View") in allowedRolesAndUsers."""
    for permission in ("Access contents information", "View"):
        doc.manage_permission(permission, ["Manager", "Editor"], acquire=False)
    doc.reindexObjectSecurity()


def assert_acl_followed(rig: Rig, vector: Vector, uid: str, before: Any) -> None:  # noqa: F811
    transaction.begin()
    acl = catalog_acl(rig, uid)
    assert acl != before
    # Taken away from anonymous users everywhere.
    assert "Anonymous" not in acl
    assert tuple(sorted(document_acl(rig, uid))) == acl
    assert {tuple(sorted(found)) for found in chunk_acl(rig, vector, uid)} == {acl}


def test_edits_while_off_wait_and_are_embedded_once_on(
    rig: Rig,  # noqa: F811
    vector: Vector,  # noqa: F811
) -> None:
    doc = rig.portal["doc1"]
    uid: str = doc.UID()
    before = catalog_acl(rig, uid)
    assert before == ("Anonymous",)
    switch(rig, False)
    # The text changes (A to B), then the permissions only.
    doc.title = "ferry timetable"
    doc.reindexObject()
    transaction.commit()
    rig.tick(3)
    restrict(doc)
    transaction.commit()
    rig.tick(3)
    transaction.begin()
    state = state_of(rig.portal)
    assert state is not None
    assert uid in state.pending
    # Old text, old permissions: the vectors of the document are gone.
    assert vector.chunk_generation(uid) is None
    assert not any("ferry" in text for text in passages(vector))

    switch(rig, True)
    vector.until_ready()
    assert any("ferry timetable" in text for text in passages(vector))
    assert vector.chunk_generation(uid) == vector.document_generation(uid)
    # The catalog, the documents table and the vectors agree on the new
    # permissions.
    assert_acl_followed(rig, vector, uid, before)


def test_permissions_only_while_on_reach_the_vectors_without_embedding(
    rig: Rig,  # noqa: F811
    vector: Vector,  # noqa: F811
) -> None:
    doc = rig.portal["doc0"]
    uid: str = doc.UID()
    before = catalog_acl(rig, uid)
    embedded = len(passages(vector))
    restrict(doc)
    transaction.commit()
    vector.until_ready()
    assert_acl_followed(rig, vector, uid, before)
    # Only the permissions changed: nothing was embedded again.
    assert len(passages(vector)) == embedded
    assert vector.chunk_generation(uid) == vector.document_generation(uid)


def test_workflow_transition_reaches_the_documents_and_the_vectors(
    rig: Rig,  # noqa: F811
    vector: Vector,  # noqa: F811
) -> None:
    from plone import api

    workflow = rig.portal.portal_workflow
    workflow.setChainForPortalTypes(("Document",), ("simple_publication_workflow",))
    doc = api.content.create(
        container=rig.portal, type="Document", id="flow", title="harbor flow"
    )
    api.content.transition(doc, "publish")
    transaction.commit()
    vector.until_ready()
    uid: str = doc.UID()
    before = catalog_acl(rig, uid)
    assert before == ("Anonymous",)
    switch(rig, False)
    api.content.transition(doc, "retract")
    transaction.commit()
    rig.tick(3)
    switch(rig, True)
    vector.until_ready()
    assert_acl_followed(rig, vector, uid, before)


def test_the_hook_runs_while_off(
    rig: Rig,  # noqa: F811
    vector: Vector,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker hands every write to vector search, on or off."""
    from collective.lancedb.indexing import plone as plone_session

    seen: list[Any] = []
    real = plone_session._vectorize

    class Spy:
        def __getattr__(self, name: str) -> Any:
            return getattr(real(), name)

        def after_apply(self, site: Any, *args: Any) -> None:
            seen.append(site)
            real().after_apply(site, *args)

    monkeypatch.setattr(plone_session, "_vectorize", lambda: Spy())
    switch(rig, False)
    doc = rig.portal["doc2"]
    doc.title = "changed while off"
    doc.reindexObject()
    transaction.commit()
    rig.tick(3)
    assert seen
