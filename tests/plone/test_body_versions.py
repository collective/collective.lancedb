"""The current body version changes in the edit's own transaction (spec 11, E0).

The index queue processor gives a document a new random version whenever
it records body work, and removes the version when it records a delete. An
ACL-only, a date-only or a workflow-only reindex leaves it as it was.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from Products.CMFCore.indexing import processQueue
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.indexing.outbox import OUTBOX_KEY
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import get_outbox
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
    portal.portal_workflow.setChainForPortalTypes(
        ["Document"], "simple_publication_workflow"
    )
    transaction.commit()
    return portal


def version(portal: Any, uid: str) -> int | None:
    outbox = get_outbox(portal)
    assert outbox is not None
    found: int | None = outbox.body_versions.get(uid)
    return found


def document(portal: Any, id: str = "doc") -> Any:
    found = api.content.create(container=portal, type="Document", id=id)
    transaction.commit()
    return found


def test_creating_a_document_gives_it_a_version(portal: Any) -> None:
    doc = document(portal)
    assert isinstance(version(portal, doc.UID()), int)


def test_a_body_edit_sets_a_new_version_in_its_transaction(portal: Any) -> None:
    doc = document(portal)
    before = version(portal, doc.UID())
    doc.title = "Changed"
    doc.reindexObject()
    processQueue()
    # Before any commit, so before the worker could run.
    assert version(portal, doc.UID()) not in (None, before)


def test_a_delete_removes_the_version(portal: Any) -> None:
    doc = document(portal)
    uid = doc.UID()
    api.content.delete(obj=portal["doc"])
    transaction.commit()
    assert version(portal, uid) is None


def test_a_document_created_again_gets_a_new_version(portal: Any) -> None:
    from plone.uuid.interfaces import IMutableUUID

    doc = document(portal)
    uid = doc.UID()
    first = version(portal, uid)
    api.content.delete(obj=portal["doc"])
    transaction.commit()
    again = api.content.create(container=portal, type="Document", id="doc2")
    IMutableUUID(again).set(uid)
    again.reindexObject()
    transaction.commit()
    assert version(portal, uid) not in (None, first)


@pytest.mark.parametrize(
    "change",
    ["publish", "acl", "dates"],
)
def test_acl_date_and_workflow_changes_keep_the_version(
    portal: Any, change: str
) -> None:
    doc = document(portal)
    before = version(portal, doc.UID())
    if change == "publish":
        api.content.transition(obj=doc, transition="publish")
    elif change == "acl":
        doc.reindexObject(idxs=["allowedRolesAndUsers"])
    else:
        doc.reindexObject(idxs=["effective", "expires"])
    transaction.commit()
    assert version(portal, doc.UID()) == before


@pytest.mark.parametrize(
    "names",
    [["Subject"], ["review_state", "Subject"], ["getObjPositionInParent"]],
)
def test_other_reindexes_set_a_new_version(portal: Any, names: list[str]) -> None:
    doc = document(portal)
    before = version(portal, doc.UID())
    doc.reindexObject(idxs=names)
    transaction.commit()
    assert version(portal, doc.UID()) not in (None, before)


def test_a_body_input_named_like_a_workflow_variable_sets_a_new_version(
    portal: Any,
) -> None:
    workflow = portal.portal_workflow["simple_publication_workflow"]
    workflow.variables.addVariable("Subject")
    workflow.variables["Subject"].setProperties(
        description="", default_expr="python:''", for_catalog=1
    )
    transaction.commit()
    doc = document(portal)
    assert "Subject" in portal.portal_workflow.getCatalogVariablesFor(doc)
    before = version(portal, doc.UID())
    doc.setSubject(["changed"])
    doc.reindexObject(idxs=["Subject"])
    transaction.commit()
    assert version(portal, doc.UID()) not in (None, before)


def test_an_aborted_edit_keeps_the_version(portal: Any) -> None:
    doc = document(portal)
    before = version(portal, doc.UID())
    doc.reindexObject()
    processQueue()
    transaction.abort()
    assert version(portal, doc.UID()) == before


def test_a_savepoint_rollback_keeps_the_version(portal: Any) -> None:
    doc = document(portal)
    before = version(portal, doc.UID())
    point = transaction.savepoint()
    doc.reindexObject()
    processQueue()
    point.rollback()
    transaction.commit()
    assert version(portal, doc.UID()) == before


def test_an_outbox_without_the_versions_records_work_without_them(
    portal: Any,
) -> None:
    # An outbox made before the versions existed (a site under migration).
    old = Outbox()
    del old.__dict__["body_versions"]
    IAnnotations(portal)[OUTBOX_KEY] = old
    transaction.commit()
    doc = api.content.create(container=portal, type="Document", id="doc")
    transaction.commit()
    outbox = get_outbox(portal)
    assert outbox is not None and outbox.body_versions is None
    assert any(uid == doc.UID() for uid, _ in outbox.by_uid)
