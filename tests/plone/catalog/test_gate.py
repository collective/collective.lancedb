"""The one check before LanceDB is read."""

from __future__ import annotations

from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from ZODB.POSException import ConflictError
from zope.component.hooks import getSite
from zope.component.hooks import setSite

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import ForkedAfterOpen
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.gate import Gate
from collective.lancedb.catalog.gate import search_gate
from collective.lancedb.config import Role
from collective.lancedb.site import active_table
from collective.lancedb.store import StoreMisconfigured
from plone import api

from .conftest import Entrance
from .conftest import role
from .conftest import set_marker

pytestmark = pytest.mark.plone


@pytest.fixture
def portal(integration: Any) -> Any:
    return integration["portal"]


def ready_with_table(portal: Any, entrance: Entrance) -> None:
    set_marker(portal, READY, table_created=True)
    entrance.backend.ensure_table(active_table(portal))


def test_gate_order(portal: Any, entrance: Entrance, search_role: None) -> None:
    # 1. no site
    assert search_gate(None) == Gate(None, reasons.LANCE_UNAVAILABLE)
    # 2. role none comes before the marker
    with role(Role.NONE):
        assert search_gate(portal).reason == reasons.ROLE_NONE
    # 3. the marker
    build_store.remove(portal)
    assert search_gate(portal).reason == reasons.NOT_BUILT
    for state, reason in [
        (NOT_BUILT, reasons.NOT_BUILT),
        (BUILDING, reasons.NOT_BUILT),
        (FAILED, reasons.BUILD_FAILED),
    ]:
        set_marker(portal, state, table_created=True)
        assert search_gate(portal).reason == reason
    assert entrance.calls == []
    # 4, 5. ready: the entrance is asked and the table must exist
    set_marker(portal, READY, table_created=True)
    assert search_gate(portal).reason == reasons.LANCE_UNAVAILABLE
    entrance.backend.ensure_table(active_table(portal))
    # 6, 7. an answer
    found = search_gate(portal)
    assert (found.reason, found.notice, found.empty) == (None, None, False)
    assert found.handle.table == active_table(portal)
    assert found.handle.site_id == "/plone"


@pytest.mark.parametrize("state", [NOT_BUILT, BUILDING, FAILED])
def test_not_ready_does_not_open_the_backend(
    portal: Any, entrance: Entrance, search_role: None, state: str
) -> None:
    set_marker(portal, state, table_created=True)
    assert search_gate(portal).handle is None
    assert entrance.calls == []


def test_ready_without_table(
    portal: Any, entrance: Entrance, search_role: None
) -> None:
    catalog = api.portal.get_tool("portal_catalog")
    catalog.manage_catalogClear()
    assert build_store.catalog_empty(portal)
    # Never created and nothing in the catalog: an empty answer, no reason.
    set_marker(portal, READY, table_created=False)
    assert search_gate(portal) == Gate(None, None, empty=True)
    # The entrance raising TableMissing is the same as a missing table.
    entrance.error = TableMissing("x")
    assert search_gate(portal) == Gate(None, None, empty=True)
    entrance.error = None
    # Created once, then lost: not a normal empty site.
    set_marker(portal, READY, table_created=True)
    assert search_gate(portal) == Gate(None, reasons.LANCE_UNAVAILABLE)
    # Content in the catalog and no table: not empty either.
    set_marker(portal, READY, table_created=False)
    setRoles(portal, TEST_USER_ID, ["Manager"])
    api.content.create(portal, "Document", id="d", title="d")
    assert not build_store.catalog_empty(portal)
    assert search_gate(portal) == Gate(None, reasons.LANCE_UNAVAILABLE)


def test_role_none(portal: Any, entrance: Entrance, search_role: None) -> None:
    ready_with_table(portal, entrance)
    with role(Role.NONE):
        assert search_gate(portal).reason == reasons.ROLE_NONE
    assert entrance.calls == []
    entrance.error = BackendDisabled("x")
    assert search_gate(portal).reason == reasons.ROLE_NONE


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (StoreMisconfigured("x"), reasons.STORE_MISCONFIGURED),
        (ForkedAfterOpen("x"), reasons.FORKED_AFTER_OPEN),
        (BackendUnavailable("x"), reasons.LANCE_UNAVAILABLE),
        (RuntimeError("x"), reasons.LANCE_ERROR),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v,
)
def test_backend_errors_map_to_reasons(
    portal: Any, entrance: Entrance, search_role: None, error: Exception, reason: str
) -> None:
    ready_with_table(portal, entrance)
    entrance.error = error
    assert search_gate(portal) == Gate(None, reason)


def test_conflict_error_is_not_swallowed(
    portal: Any, entrance: Entrance, search_role: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready_with_table(portal, entrance)
    entrance.error = ConflictError()
    with pytest.raises(ConflictError):
        search_gate(portal)
    entrance.error = None

    def conflict(site: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(build_store, "load", conflict)
    with pytest.raises(ConflictError):
        search_gate(portal)


def test_stale_freshness_is_a_notice_not_a_refusal(
    portal: Any, entrance: Entrance, search_role: None
) -> None:
    ready_with_table(portal, entrance)
    entrance.freshness = "stale"
    found = search_gate(portal)
    assert (found.reason, found.notice) == (None, reasons.STALE_INDEX)
    assert found.handle is not None
    entrance.freshness = "catching_up"
    assert search_gate(portal).notice is None


def test_ready_but_fresh_pending_is_not_built(
    portal: Any, entrance: Entrance, search_role: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready_with_table(portal, entrance)
    # A site without a manifest is read.
    assert gate.fresh_pending(portal) is False
    assert search_gate(portal).reason is None
    monkeypatch.setattr(gate, "fresh_pending", lambda site: True)
    entrance.calls.clear()
    assert search_gate(portal) == Gate(None, reasons.NOT_BUILT)
    assert entrance.calls == []


def test_broken_marker(portal: Any, entrance: Entrance, search_role: None) -> None:
    set_marker(portal, READY)
    portal.portal_registry.records[build_store.RECORD].value = "{not json"
    assert search_gate(portal) == Gate(None, reasons.LANCE_UNAVAILABLE)
    portal.portal_registry.records[build_store.RECORD].value = '{"state": "odd"}'
    assert search_gate(portal) == Gate(None, reasons.LANCE_UNAVAILABLE)
    assert entrance.calls == []


def test_marker_is_read_from_the_catalog_site(
    portal: Any, entrance: Entrance, search_role: None
) -> None:
    ready_with_table(portal, entrance)
    previous = getSite()
    setSite(None)
    try:
        assert search_gate(portal).reason is None
    finally:
        setSite(previous)
    assert entrance.calls == [portal]
