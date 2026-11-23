"""The vector state of a site is made at install."""

from __future__ import annotations

from typing import Any

import pytest
from BTrees.OOBTree import OOBTree
from persistent.mapping import PersistentMapping
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from plone.base.utils import get_installer
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.vector import state

pytestmark = pytest.mark.plone


def test_install_creates_the_vector_state(integration: Any) -> None:
    record = IAnnotations(integration["portal"])[state.KEY]
    assert type(record) is PersistentMapping
    assert dict(record, pending=None, failed=None, truncated=None) == dict(
        state.new_record(), pending=None, failed=None, truncated=None
    )
    assert type(record["pending"]) is OOBTree
    assert state.VectorState(record).state == "absent"


def test_profile_run_again_keeps_the_vector_state(integration: Any) -> None:
    from collective.lancedb.setuphandlers import _create_vector_state

    portal = integration["portal"]
    record = IAnnotations(portal)[state.KEY]
    record["missed"] = True
    _create_vector_state(portal)
    assert IAnnotations(portal)[state.KEY] is record
    assert record["missed"] is True


def test_uninstall_removes_the_vector_state(integration: Any) -> None:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )
    assert state.KEY not in IAnnotations(portal)
