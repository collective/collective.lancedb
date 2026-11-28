"""Install replaces SearchableText; uninstall puts the plain index back."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from Products.PluginIndexes.FieldIndex.FieldIndex import FieldIndex

from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.index import LanceTextIndex
from collective.lancedb.catalog.replace import ReplaceResult
from collective.lancedb.catalog.replace import RoleRefused
from collective.lancedb.catalog.replace import replace_searchable_text
from collective.lancedb.catalog.uninstall import restore_plain_index
from collective.lancedb.config import Role
from collective.lancedb.config import current_settings
from plone import api

from .conftest import role
from .conftest import set_marker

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


def make_plain(portal: Any) -> None:
    restore_plain_index(portal)
    assert meta_type(portal) == "ZCTextIndex"


def other_indexes(portal: Any) -> dict[str, str]:
    indexes = portal.portal_catalog._catalog.indexes
    return {name: index.meta_type for name, index in indexes.items() if name != NAME}


def test_layer_applies_profile_as_writer_and_returns_to_none(portal: Any) -> None:
    assert current_settings().role is Role.NONE
    assert meta_type(portal) == "LanceTextIndex"
    assert build_store.load(portal) == Marker(NOT_BUILT)


def test_replace_plain_index(portal: Any) -> None:
    make_plain(portal)
    with role(Role.WRITER):
        result = replace_searchable_text(portal)
    assert result == ReplaceResult("replaced", True, "ZCTextIndex")
    assert meta_type(portal) == "LanceTextIndex"
    assert build_store.load(portal) == Marker(NOT_BUILT)


def test_create_when_missing(portal: Any) -> None:
    portal.portal_catalog.delIndex(NAME)
    build_store.remove(portal)
    with role(Role.READER):
        result = replace_searchable_text(portal)
    assert result == ReplaceResult("created", True, "")
    assert meta_type(portal) == "LanceTextIndex"


def test_idempotent(portal: Any) -> None:
    index = portal.portal_catalog._catalog.indexes[NAME]
    with role(Role.WRITER):
        result = replace_searchable_text(portal)
    assert result == ReplaceResult("already", True, "LanceTextIndex")
    assert portal.portal_catalog._catalog.indexes[NAME] is index


def test_other_type_is_kept_with_warning(
    portal: Any, caplog: pytest.LogCaptureFixture
) -> None:
    portal.portal_catalog.delIndex(NAME)
    portal.portal_catalog.addIndex(NAME, FieldIndex(NAME))
    with role(Role.WRITER), caplog.at_level(logging.WARNING):
        result = replace_searchable_text(portal)
    assert result == ReplaceResult("skipped_other_type", False, "FieldIndex")
    assert meta_type(portal) == "FieldIndex"
    assert "another add-on" in caplog.text


def test_solr_profile_is_kept_with_warning(
    portal: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    make_plain(portal)
    setup = portal.portal_setup
    original = setup.getLastVersionForProfile

    def version(profile: str) -> Any:
        return "1" if profile == "collective.solr:default" else original(profile)

    monkeypatch.setattr(setup, "getLastVersionForProfile", version)
    with role(Role.WRITER), caplog.at_level(logging.WARNING):
        result = replace_searchable_text(portal)
    assert result == ReplaceResult("skipped_solr", False, "ZCTextIndex")
    assert meta_type(portal) == "ZCTextIndex"
    assert "collective.solr" in caplog.text


def test_role_none_is_refused_and_nothing_changes(portal: Any) -> None:
    make_plain(portal)
    assert current_settings().role is Role.NONE
    with pytest.raises(RoleRefused):
        replace_searchable_text(portal)
    assert meta_type(portal) == "ZCTextIndex"
    assert build_store.load(portal) is None


def test_failure_aborts(portal: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    make_plain(portal)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("cannot add")

    monkeypatch.setattr(portal.portal_catalog, "addIndex", broken)
    with role(Role.WRITER), pytest.raises(RuntimeError):
        replace_searchable_text(portal)
    assert build_store.load(portal) is None


def test_marker_written_only_when_absent(portal: Any) -> None:
    set_marker(portal, READY, table_created=True)
    make_plain(portal)  # removes the marker
    set_marker(portal, READY, table_created=True)
    with role(Role.WRITER):
        replace_searchable_text(portal)
    assert build_store.load(portal) == Marker(READY, table_created=True)


def test_reapplying_the_profile_keeps_ready(portal: Any) -> None:
    set_marker(portal, READY, table_created=True)
    with role(Role.WRITER):
        portal.portal_setup.runAllImportStepsFromProfile(
            "profile-collective.lancedb:default"
        )
    assert build_store.load(portal) == Marker(READY, table_created=True)
    assert meta_type(portal) == "LanceTextIndex"


def test_other_indexes_unchanged(portal: Any) -> None:
    before = other_indexes(portal)
    make_plain(portal)
    with role(Role.WRITER):
        replace_searchable_text(portal)
    assert other_indexes(portal) == before


def test_uninstall_restores_empty_plain_index(portal: Any) -> None:
    from Products.CMFCore.indexing import processQueue

    api.content.create(portal, "Document", id="d", title="kumquat")
    processQueue()
    assert restore_plain_index(portal) is True
    index = portal.portal_catalog._catalog.getIndex(NAME)
    assert index.meta_type == "ZCTextIndex"
    assert index.getLexiconURL() is not None
    assert index.indexSize() == 0
    # Matches nothing until SearchableText is reindexed: never everything.
    assert len(portal.portal_catalog(SearchableText="kumquat")) == 0
    portal.portal_catalog.manage_reindexIndex(ids=[NAME])
    assert len(portal.portal_catalog(SearchableText="kumquat")) == 1


def test_uninstall_leaves_other_types(portal: Any) -> None:
    portal.portal_catalog.delIndex(NAME)
    portal.portal_catalog.addIndex(NAME, FieldIndex(NAME))
    assert restore_plain_index(portal) is False
    assert meta_type(portal) == "FieldIndex"
    portal.portal_catalog.delIndex(NAME)
    assert restore_plain_index(portal) is False
    assert meta_type(portal) is None


def test_uninstall_removes_marker(portal: Any) -> None:
    set_marker(portal, READY)
    restore_plain_index(portal)
    assert build_store.load(portal) is None


def test_uninstall_allowed_with_role_none(portal: Any, integration: Any) -> None:
    from plone.base.utils import get_installer

    assert current_settings().role is Role.NONE
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )
    assert meta_type(portal) == "ZCTextIndex"
    assert build_store.load(portal) is None


def test_new_type_is_addable_by_meta_type(portal: Any) -> None:
    catalog = portal.portal_catalog
    catalog.delIndex(NAME)
    catalog.addIndex(NAME, "LanceTextIndex")
    assert isinstance(catalog._catalog.getIndex(NAME), LanceTextIndex)
