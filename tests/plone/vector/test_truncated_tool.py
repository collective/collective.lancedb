"""The list of documents cut at the chunk limit, for an operator's shell."""

from __future__ import annotations

from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.vector.state import KEY
from collective.lancedb.vector.state import TRUNCATED
from collective.lancedb.vector.state import remove_record
from collective.lancedb.vector.state import state_of
from collective.lancedb.vector.tools import truncated_documents
from plone import api

pytestmark = pytest.mark.plone

SECRET = "a body that never leaves the site"


def cut_document(portal: Any) -> str:
    from plone.app.textfield.value import RichTextValue
    from Products.CMFCore.indexing import processQueue

    setRoles(portal, TEST_USER_ID, ["Manager"])
    folder = api.content.create(portal, "Folder", id="folder", title="Folder")
    page = api.content.create(folder, "Document", id="long", title="A long page")
    page.text = RichTextValue(SECRET, "text/plain", "text/html")
    processQueue()
    uid = page.UID()
    state = state_of(portal)
    assert state is not None
    state.embedded(uid, truncated=True, body_version=1)
    state.embedded("gone-from-the-catalog", truncated=True, body_version=1)
    return uid


def test_the_list_names_each_cut_document_without_its_text(integration: Any) -> None:
    portal = integration["portal"]
    uid = cut_document(portal)
    found = truncated_documents(integration["app"], "/".join(portal.getPhysicalPath()))
    assert found is not None
    by_uid = {item["uid"]: item for item in found}
    assert by_uid[uid] == {
        "uid": uid,
        "path": "/".join(portal.getPhysicalPath()) + "/folder/long",
        "title": "A long page",
    }
    assert by_uid["gone-from-the-catalog"] == {
        "uid": "gone-from-the-catalog",
        "path": None,
        "title": None,
    }
    assert SECRET not in repr(found)


def test_an_old_record_has_no_list_yet(integration: Any) -> None:
    portal = integration["portal"]
    del IAnnotations(portal)[KEY][TRUNCATED]
    assert truncated_documents(integration["app"], portal.getId()) is None


def test_a_site_without_vector_search_has_an_empty_list(integration: Any) -> None:
    portal = integration["portal"]
    remove_record(portal)
    assert truncated_documents(integration["app"], portal.getId()) == []
