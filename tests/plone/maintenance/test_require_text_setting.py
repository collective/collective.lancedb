"""The setting that asks for words on the search page: installed off,
added by the upgrade step, kept by it, removed on uninstall."""

from __future__ import annotations

from typing import Any

import pytest

pytestmark = pytest.mark.plone

PREFIX = "collective.lancedb"
KEY = f"{PREFIX}.site_search_require_text"
PROFILE = "collective.lancedb:default"


def test_installed_off(integration: Any) -> None:
    registry = integration["portal"].portal_registry
    assert registry[KEY] is False


def test_upgrade_adds_it_and_keeps_the_rest(integration: Any) -> None:
    portal = integration["portal"]
    registry = portal.portal_registry
    registry[f"{PREFIX}.site_search_mode"] = "hybrid"
    registry[f"{PREFIX}.vector_enabled"] = True
    del registry.records[KEY]
    setup = portal.portal_setup
    setup.setLastVersionForProfile(PROFILE, "1001")
    setup.upgradeProfile(PROFILE)
    assert registry[KEY] is False
    assert registry[f"{PREFIX}.site_search_mode"] == "hybrid"
    assert registry[f"{PREFIX}.vector_enabled"] is True
    assert setup.getLastVersionForProfile(PROFILE) == ("1002",)


def test_running_the_upgrade_again_keeps_the_value(integration: Any) -> None:
    portal = integration["portal"]
    registry = portal.portal_registry
    registry[KEY] = True
    setup = portal.portal_setup
    setup.setLastVersionForProfile(PROFILE, "1001")
    setup.upgradeProfile(PROFILE)
    assert registry[KEY] is True


def test_a_missing_record_reads_as_off(integration: Any) -> None:
    from collective.lancedb.browser.search import site_search_require_text

    portal = integration["portal"]
    del portal.portal_registry.records[KEY]
    assert site_search_require_text(portal) is False


def test_uninstall_removes_it_and_leaves_other_packages(integration: Any) -> None:
    from plone.app.testing import TEST_USER_ID
    from plone.app.testing import setRoles
    from plone.base.utils import get_installer

    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    registry = portal.portal_registry
    assert "plone.sort_on" in registry.records
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )
    assert KEY not in registry.records
    assert "plone.sort_on" in registry.records
