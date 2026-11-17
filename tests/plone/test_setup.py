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


def test_searchable_text_is_replaced(integration: Any) -> None:
    catalog = integration["portal"].portal_catalog
    index = catalog._catalog.getIndex("SearchableText")
    assert index.meta_type == "LanceTextIndex"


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


def test_install_creates_outbox_and_state(integration: Any) -> None:
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import get_writer_state

    portal = integration["portal"]
    assert get_outbox(portal) is not None
    state = get_writer_state(portal)
    assert state is not None and state.published() is None  # nothing written yet


def test_uninstall_removes_outbox_and_state(integration: Any) -> None:
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import get_writer_state

    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    assert get_writer_state(portal) is not None
    get_installer(portal, integration["request"]).uninstall_product(PACKAGE)
    assert get_outbox(portal) is None
    assert get_writer_state(portal) is None
