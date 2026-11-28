"""GenericSetup and plone.restapi with the full-text index type."""

from __future__ import annotations

from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from Products.CMFCore.indexing import processQueue
from Products.GenericSetup.interfaces import IBody
from Products.GenericSetup.tests.common import DummyExportContext
from Products.GenericSetup.tests.common import DummyImportContext
from zope.component import getMultiAdapter

from collective.lancedb.catalog.index import LanceTextIndex
from plone import api

pytestmark = pytest.mark.plone

NAME = "SearchableText"


@pytest.fixture
def portal(integration: Any) -> Any:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    return portal


def meta_type(portal: Any) -> str | None:
    index = portal.portal_catalog._catalog.indexes.get(NAME)
    return None if index is None else str(index.meta_type)


def catalog_body(portal: Any) -> bytes:
    catalog = portal.portal_catalog
    adapter = getMultiAdapter((catalog, DummyExportContext(portal)), IBody)
    return bytes(adapter.body)


def test_export_writes_name_and_meta_type_only(portal: Any) -> None:
    body = catalog_body(portal).decode()
    (line,) = [line for line in body.splitlines() if f'name="{NAME}"' in line]
    assert 'meta_type="LanceTextIndex"' in line
    assert line.strip().endswith("/>")


def cmfplone_searchable_text_node() -> str:
    """CMFPlone's own SearchableText node, as its catalog.xml writes it."""
    import os
    import re

    import Products.CMFPlone

    path = os.path.join(
        os.path.dirname(Products.CMFPlone.__file__), "profiles/default/catalog.xml"
    )
    with open(path, encoding="utf-8") as stream:
        xml = stream.read()
    (node,) = re.findall(
        r'<index[^>]*name="SearchableText"[^>]*>.*?</index>', xml, flags=re.S
    )
    assert 'meta_type="ZCTextIndex"' in node
    return node


def test_cmfplone_catalog_step_keeps_the_type(portal: Any) -> None:
    # Applying CMFPlone's catalog.xml again without purge: the importer hands
    # the ZCTextIndex node to the existing index's adapter, which changes
    # nothing. (The whole step is not run here: another index's adapter
    # fails on its own in this environment, before SearchableText.)
    catalog = portal.portal_catalog
    adapter = getMultiAdapter((catalog, DummyImportContext(portal, purge=False)), IBody)
    adapter.body = (
        '<?xml version="1.0"?>\n<object name="portal_catalog">'
        + cmfplone_searchable_text_node()
        + "</object>"
    ).encode()
    assert meta_type(portal) == "LanceTextIndex"


def test_export_then_import_into_empty_catalog_creates_the_type(portal: Any) -> None:
    body = catalog_body(portal).decode()
    (node,) = [line.strip() for line in body.splitlines() if f'name="{NAME}"' in line]
    catalog = portal.portal_catalog
    catalog.delIndex(NAME)
    assert meta_type(portal) is None
    adapter = getMultiAdapter((catalog, DummyImportContext(portal, purge=False)), IBody)
    adapter.body = (
        '<?xml version="1.0"?>\n<object name="portal_catalog">' + node + "</object>"
    ).encode()
    assert isinstance(catalog._catalog.getIndex(NAME), LanceTextIndex)


def test_purge_gives_plain_empty_index_not_everything(portal: Any) -> None:
    api.content.create(portal, "Document", id="d", title="kumquat")
    processQueue()
    portal.portal_setup.runImportStepFromProfile(
        "profile-Products.CMFPlone:plone",
        "catalog",
        run_dependencies=False,
        purge_old=True,
    )
    # Outside what the package handles: the index is plain and empty, so a
    # text search finds nothing (not every document) until reindexed.
    assert meta_type(portal) == "ZCTextIndex"
    assert len(portal.portal_catalog(SearchableText="kumquat")) == 0


def test_rest_search_does_not_fail_on_the_index_type(
    portal: Any, integration: Any
) -> None:
    # The layer does not load plone.restapi's own configuration, so the
    # parser that @search looks up per index is checked directly.
    from plone.restapi.interfaces import IIndexQueryParser

    index = portal.portal_catalog._catalog.getIndex(NAME)
    parser = getMultiAdapter((index, portal, integration["request"]), IIndexQueryParser)
    assert parser.parse("kumquat") == "kumquat"
