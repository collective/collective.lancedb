"""Smoke tests: the add-on installs and uninstalls cleanly.

The add-on does not touch the catalog yet, so SearchableText must stay a
ZCTextIndex after the install.
"""

from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from plone.base.utils import get_installer
from plone.browserlayer.utils import registered_layers

from collective.lancedb.interfaces import ICollectiveLancedbLayer

pytestmark = pytest.mark.plone

PACKAGE = "collective.lancedb"


def test_product_is_installed(integration: Any) -> None:
    installer = get_installer(integration["portal"], integration["request"])
    assert installer.is_product_installed(PACKAGE)


def test_browser_layer_is_registered(integration: Any) -> None:
    assert ICollectiveLancedbLayer in registered_layers()


def test_searchable_text_is_still_a_zctextindex(integration: Any) -> None:
    catalog = integration["portal"].portal_catalog
    index = catalog._catalog.getIndex("SearchableText")
    assert index.meta_type == "ZCTextIndex"


def test_uninstall_removes_the_browser_layer(integration: Any) -> None:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    installer = get_installer(portal, integration["request"])
    installer.uninstall_product(PACKAGE)
    assert not installer.is_product_installed(PACKAGE)
    assert ICollectiveLancedbLayer not in registered_layers()


def test_uninstall_removes_the_outbox(integration: Any) -> None:
    from collective.lancedb.indexing.outbox import get_outbox

    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    assert get_outbox(portal) is not None
    get_installer(portal, integration["request"]).uninstall_product(PACKAGE)
    assert get_outbox(portal) is None
