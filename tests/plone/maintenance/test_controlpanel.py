"""@@lancedb-controlpanel and its registry records."""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from plone.base.utils import get_installer
from zope.schema.interfaces import TooSmall

from collective.lancedb import reasons
from collective.lancedb.interfaces import ILanceDBSettings
from collective.lancedb.interfaces import retention_minimum
from collective.lancedb.interfaces import retention_reader_bound
from collective.lancedb.vector.service import search_unavailable_reason

from .conftest import Site

pytestmark = pytest.mark.plone

PREFIX = "collective.lancedb"


def test_controlpanel_is_registered(site: Site) -> None:
    configlets = site.portal.portal_controlpanel.listActions()
    found = [c for c in configlets if c.getId() == "collective-lancedb"]
    assert len(found) == 1
    assert found[0].permissions == ("collective.lancedb: Manage search",)
    browser = site.browser("siteadmin")
    browser.open(f"{site.url}/@@lancedb-controlpanel")
    assert browser.headers["status"].startswith("200")
    assert "form.widgets.retention_seconds" in browser.contents
    assert "@@lancedb-status" in browser.contents
    editor = site.browser("editor")
    editor.handleErrors = True
    editor.open(f"{site.url}/@@lancedb-controlpanel")
    assert "form.widgets.retention_seconds" not in editor.contents


def test_defaults_are_in_the_registry(site: Site) -> None:
    registry = site.portal.portal_registry
    settings = registry.forInterface(ILanceDBSettings, prefix=PREFIX)
    assert (settings.retention_seconds, settings.optimize_rows) == (900, 1000)


def test_retention_below_bound_is_rejected(site: Site) -> None:
    assert retention_minimum() == max(300, retention_reader_bound())
    registry = site.portal.portal_registry
    settings = registry.forInterface(ILanceDBSettings, prefix=PREFIX)
    with pytest.raises(TooSmall):
        settings.retention_seconds = retention_minimum() - 1
    with pytest.raises(TooSmall):
        settings.optimize_rows = 99
    browser = site.browser("siteadmin")
    browser.open(f"{site.url}/@@lancedb-controlpanel")
    browser.getControl(name="form.widgets.retention_seconds").value = "100"
    browser.getControl(name="form.buttons.save").click()
    assert "There were some errors" in browser.contents
    transaction.begin()
    assert settings.retention_seconds == 900
    browser.getControl(name="form.widgets.retention_seconds").value = "1200"
    browser.getControl(name="form.buttons.save").click()
    transaction.begin()
    assert settings.retention_seconds == 1200


def test_uninstall_removes_controlpanel_and_records(integration: Any) -> None:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )
    ids = [c.getId() for c in portal.portal_controlpanel.listActions()]
    assert "collective-lancedb" not in ids
    assert f"{PREFIX}.retention_seconds" not in portal.portal_registry.records
    assert f"{PREFIX}.optimize_rows" not in portal.portal_registry.records


def test_search_page_ranking_is_a_setting(site: Site) -> None:
    registry = site.portal.portal_registry
    settings = registry.forInterface(ILanceDBSettings, prefix=PREFIX)
    assert settings.site_search_mode == "keyword"
    browser = site.browser("siteadmin")
    browser.open(f"{site.url}/@@lancedb-controlpanel")
    assert "form.widgets.site_search_mode" in browser.contents
    # Only with the hybrid ranking asked for: whether it is available.
    assert "lancedb-site-search-state" not in browser.contents
    settings.site_search_mode = "hybrid"
    transaction.commit()
    browser.open(f"{site.url}/@@lancedb-controlpanel")
    # Vector search is off by default, or not installed in this
    # environment: the line names the reason this process has.
    reason = search_unavailable_reason(site.portal)
    assert reason in reasons.NOT_OFFERED
    assert (
        f"Hybrid ranking of the search page: not available ({reason})"
        in browser.contents
    )


def test_upgrade_adds_the_search_page_setting(site: Site) -> None:
    registry = site.portal.portal_registry
    key = f"{PREFIX}.site_search_mode"
    del registry.records[key]
    setup = site.portal.portal_setup
    setup.setLastVersionForProfile("collective.lancedb:default", "1000")
    from Products.GenericSetup.upgrade import listUpgradeSteps

    steps = listUpgradeSteps(setup, "collective.lancedb:default", "1000")
    assert steps
    setup.upgradeProfile("collective.lancedb:default")
    assert registry.records[key].value == "keyword"
    assert setup.getLastVersionForProfile("collective.lancedb:default") == ("1002",)


def test_upgrade_keeps_the_other_settings(site: Site) -> None:
    registry = site.portal.portal_registry
    registry[f"{PREFIX}.vector_enabled"] = True
    registry[f"{PREFIX}.optimize_rows"] = 2000
    del registry.records[f"{PREFIX}.site_search_mode"]
    setup = site.portal.portal_setup
    setup.setLastVersionForProfile("collective.lancedb:default", "1000")
    setup.upgradeProfile("collective.lancedb:default")
    assert registry[f"{PREFIX}.vector_enabled"] is True
    assert registry[f"{PREFIX}.optimize_rows"] == 2000
    assert registry[f"{PREFIX}.site_search_mode"] == "keyword"
