"""The index queue processor records work in the outbox."""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import TEST_USER_ID
from plone.app.testing import login
from plone.app.testing import setRoles
from Products.CMFCore.indexing import processQueue
from Products.CMFCore.interfaces import IIndexQueueProcessor
from zope.annotation.interfaces import IAnnotations
from zope.component import queryUtility

from collective.lancedb.indexing.outbox import OUTBOX_KEY
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.processor import LanceQueueProcessor
from plone import api

pytestmark = [
    pytest.mark.plone,
    # Plone's own templates call a deprecated helper while content is made.
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def kinds(portal: Any, uid: str) -> list[str]:
    outbox = get_outbox(portal)
    assert outbox is not None
    return [
        outbox.jobs[job_id]["kind"]
        for _uid, job_id in outbox.by_uid.keys(min=(uid, ""), max=(uid, "\uffff"))
        if outbox.jobs[job_id]["state"] == "pending"
    ]


@pytest.fixture
def portal(integration: Any) -> Any:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    return portal


@pytest.fixture
def committed_portal(functional: Any) -> Any:
    portal = functional["portal"]
    login(functional["app"], SITE_OWNER_NAME)
    return portal


def test_processor_is_registered_by_zcml(integration: Any) -> None:
    processor = queryUtility(IIndexQueueProcessor, name="collective.lancedb")
    assert isinstance(processor, LanceQueueProcessor)


def test_install_creates_the_outbox(integration: Any) -> None:
    assert get_outbox(integration["portal"]) is not None


def test_save_enqueues_in_same_transaction(portal: Any) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    processQueue()
    assert kinds(portal, document.UID()) == ["upsert"]


def test_same_uid_twice_in_one_transaction_is_one_job(portal: Any) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    processQueue()
    document.title = "Changed"
    document.reindexObject(idxs=["allowedRolesAndUsers"])
    processQueue()
    document.reindexObject()
    processQueue()
    assert kinds(portal, document.UID()) == ["upsert"]


def test_site_without_outbox_is_skipped(portal: Any) -> None:
    IAnnotations(portal).pop(OUTBOX_KEY)
    document = api.content.create(container=portal, type="Document", id="doc")
    processQueue()
    assert document.UID()
    assert get_outbox(portal) is None


def test_abort_leaves_no_job(committed_portal: Any) -> None:
    portal = committed_portal
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    processQueue()
    assert kinds(portal, uid) == ["upsert"]
    transaction.abort()
    assert kinds(portal, uid) == []


def test_delete_enqueues_delete(committed_portal: Any) -> None:
    portal = committed_portal
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    outbox = get_outbox(portal)
    assert outbox is not None
    for work in outbox.claim(10, now=2**62):
        outbox.complete(work)
    transaction.commit()
    api.content.delete(obj=portal["doc"])
    transaction.commit()
    assert kinds(portal, uid) == ["delete"]


def test_security_reindex_enqueues_security_update(committed_portal: Any) -> None:
    portal = committed_portal
    document = api.content.create(container=portal, type="Document", id="doc")
    transaction.commit()
    outbox = get_outbox(portal)
    assert outbox is not None
    for work in outbox.claim(10, now=2**62):
        outbox.complete(work)
    transaction.commit()
    document.reindexObject(idxs=["allowedRolesAndUsers"])
    transaction.commit()
    assert kinds(portal, document.UID()) == ["security_update"]


def test_position_reindex_enqueues_nothing(committed_portal: Any) -> None:
    portal = committed_portal
    document = api.content.create(container=portal, type="Document", id="doc")
    transaction.commit()
    outbox = get_outbox(portal)
    assert outbox is not None
    for work in outbox.claim(10, now=2**62):
        outbox.complete(work)
    transaction.commit()
    document.reindexObject(idxs=["getObjPositionInParent", "modified"])
    transaction.commit()
    assert kinds(portal, document.UID()) == []


def test_move_becomes_upsert(committed_portal: Any) -> None:
    portal = committed_portal
    source = api.content.create(container=portal, type="Folder", id="a")
    target = api.content.create(container=portal, type="Folder", id="b")
    document = api.content.create(container=source, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    outbox = get_outbox(portal)
    assert outbox is not None
    for work in outbox.claim(10, now=2**62):
        outbox.complete(work)
    transaction.commit()
    api.content.move(source=source["doc"], target=target)
    transaction.commit()
    assert kinds(portal, uid) == ["upsert"]
