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


def test_edits_while_off_wait_and_are_embedded_once_on(
    rig: Rig,  # noqa: F811
    vector: Vector,  # noqa: F811
) -> None:
    doc = rig.portal["doc1"]
    uid: str = doc.UID()
    switch(rig, False)
    # The text changes (A to B), then the permissions only.
    doc.title = "ferry timetable"
    doc.reindexObject()
    transaction.commit()
    rig.tick(3)
    doc.manage_permission("View", ["Manager", "Editor"], acquire=False)
    doc.reindexObjectSecurity()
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
    # The vectors carry the permissions the documents table has now.
    assert chunk_acl(rig, vector, uid) == {document_acl(rig, uid)}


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
