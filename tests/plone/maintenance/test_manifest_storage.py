"""The three mappings made at install, and kept by builds and reindexes."""

from __future__ import annotations

from typing import Any

import pytest
from persistent.mapping import PersistentMapping
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from plone.base.utils import get_installer
from zope.annotation.interfaces import IAnnotations
from zope.component.hooks import getSite
from zope.component.hooks import setSite

from collective.lancedb.catalog import build
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.indexing.events import BuildFinished
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.site import site_id_of

from ..catalog.conftest import set_marker

pytestmark = pytest.mark.plone


@pytest.fixture
def portal(integration: Any) -> Any:
    portal = integration["portal"]
    previous = getSite()
    setSite(portal)
    yield portal
    setSite(previous)


def test_install_creates_three_mappings(portal: Any) -> None:
    annotations = IAnnotations(portal)
    for key in manifest.KEYS:
        assert type(annotations[key]) is PersistentMapping
    found = manifest.read(portal)
    assert found == manifest.ManifestRecord(0, 0, 0, False, None, None, None)


def test_first_build_records_manifest(portal: Any) -> None:
    set_marker(portal, BUILDING)
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    found = manifest.read(portal)
    assert found is not None
    assert found.active == 1
    assert found.versions == manifest.current_versions()


def test_reindex_all_does_not_reset_table_seq(portal: Any) -> None:
    manifest.record_first_build(portal)
    manifest.record_switch(portal, manifest.allocate_seq(portal), now=1.0)
    before = manifest.read(portal)
    actions.run(portal, "reindex_all", now=2.0)
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    assert manifest.read(portal) == before


def test_uninstall_removes_mappings_and_settings_only(
    portal: Any, integration: Any
) -> None:
    from plone.registry import Record
    from plone.registry import field

    registry = portal.portal_registry
    registry.records["collective.lancedbx.other"] = Record(field.TextLine(), "keep")
    others = {
        name for name in registry.records if not name.startswith("collective.lancedb.")
    }
    setRoles(portal, TEST_USER_ID, ["Manager"])
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )
    annotations = IAnnotations(portal)
    assert not any(key in annotations for key in manifest.KEYS)
    assert not any(name.startswith("collective.lancedb.") for name in registry.records)
    assert others <= set(registry.records)
