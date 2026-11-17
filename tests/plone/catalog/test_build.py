"""The build marker and the outbox's build, moving together."""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from zope.component.hooks import getSite
from zope.component.hooks import setSite

from collective.lancedb.catalog import build
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.build_state import Refused
from collective.lancedb.indexing.events import BuildFinished
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.site import site_id_of

from .conftest import set_marker

pytestmark = pytest.mark.plone


@pytest.fixture
def portal(integration: Any) -> Any:
    portal = integration["portal"]
    assert get_outbox(portal) is not None
    return portal


def state(portal: Any) -> str:
    marker = build_store.load(portal)
    assert isinstance(marker, Marker)
    return marker.state


@pytest.fixture
def requests(portal: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The calls of the outbox's request_build."""
    calls: list[dict[str, Any]] = []
    outbox = get_outbox(portal)
    original = type(outbox).request_build

    def spy(self: Any, *, now: int, restart: bool = False) -> bool:
        calls.append({"now": now, "restart": restart})
        return original(self, now=now, restart=restart)

    monkeypatch.setattr(type(outbox), "request_build", spy)
    return calls


def test_sync_requests_build_and_marks_building_in_one_transaction(
    portal: Any, requests: list[dict[str, Any]]
) -> None:
    set_marker(portal, NOT_BUILT)
    outbox = get_outbox(portal)
    savepoint = transaction.savepoint()
    marker = build.sync_build_state(portal, outbox, now_us=100)
    assert marker is not None and marker.state == BUILDING
    assert state(portal) == BUILDING
    assert requests == [{"now": 100, "restart": False}]
    assert outbox.build_progress() is not None
    savepoint.rollback()
    assert state(portal) == NOT_BUILT
    assert get_outbox(portal).build_progress() is None


def test_sync_does_nothing_without_marker(
    portal: Any, requests: list[dict[str, Any]]
) -> None:
    build_store.remove(portal)
    assert build.sync_build_state(portal, get_outbox(portal), now_us=1) is None
    assert build_store.load(portal) is None
    assert requests == []


def test_sync_is_idempotent_while_building(
    portal: Any, requests: list[dict[str, Any]]
) -> None:
    set_marker(portal, NOT_BUILT)
    outbox = get_outbox(portal)
    build.sync_build_state(portal, outbox, now_us=1)
    build.sync_build_state(portal, outbox, now_us=2)
    build.sync_build_state(portal, outbox, now_us=3)
    assert len(requests) == 1
    assert state(portal) == BUILDING


def test_build_finished_marks_ready(portal: Any) -> None:
    set_marker(portal, BUILDING)
    assert getSite() is portal
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    marker = build_store.load(portal)
    assert isinstance(marker, Marker)
    assert marker.state == READY
    assert marker.finished is not None


def test_build_finished_for_another_site_is_ignored(
    portal: Any, caplog: pytest.LogCaptureFixture
) -> None:
    set_marker(portal, BUILDING)
    build.on_build_finished(BuildFinished("/other"))
    assert state(portal) == BUILDING
    previous = getSite()
    setSite(None)
    try:
        build.on_build_finished(BuildFinished(site_id_of(portal)))
    finally:
        setSite(previous)
    assert state(portal) == BUILDING
    assert "not the current one" in caplog.text


def test_sync_repairs_building_when_no_build_is_running(portal: Any) -> None:
    set_marker(portal, BUILDING)
    outbox = get_outbox(portal)
    assert outbox.build_progress() is None
    build.sync_build_state(portal, outbox, now_us=5)
    assert state(portal) == READY


@pytest.mark.parametrize("current", [READY, FAILED, NOT_BUILT])
def test_build_finished_does_not_override_manual_ready_or_failed(
    portal: Any, current: str
) -> None:
    set_marker(portal, current)
    before = build_store.load(portal)
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    assert build_store.load(portal) == before


def test_reset_then_sync_requests_a_new_build(
    portal: Any, requests: list[dict[str, Any]]
) -> None:
    set_marker(portal, READY, table_created=True)
    build.reset(portal, now=10)
    marker = build_store.load(portal)
    assert marker == Marker(NOT_BUILT, table_created=True)
    assert requests == [{"now": 10, "restart": True}]
    outbox = get_outbox(portal)
    assert outbox.rows_untrusted()
    build.sync_build_state(portal, outbox, now_us=11)
    assert state(portal) == BUILDING
    assert requests[-1] == {"now": 11, "restart": False}


def test_reset_without_marker_does_nothing(
    portal: Any, requests: list[dict[str, Any]]
) -> None:
    build_store.remove(portal)
    build.reset(portal, now=1)
    assert build_store.load(portal) is None
    assert requests == []


def test_reset_is_one_transaction(portal: Any) -> None:
    set_marker(portal, READY, table_created=True)
    savepoint = transaction.savepoint()
    build.reset(portal, now=10)
    assert get_outbox(portal).build_progress() is not None
    savepoint.rollback()
    assert state(portal) == READY
    assert get_outbox(portal).build_progress() is None


def test_mark_ready_refused_without_table(
    portal: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from plone.app.testing import TEST_USER_ID
    from plone.app.testing import setRoles

    from plone import api

    setRoles(portal, TEST_USER_ID, ["Manager"])
    api.content.create(portal, "Document", id="d", title="d")
    set_marker(portal, BUILDING)
    monkeypatch.setattr(gate, "table_present", lambda site: False)
    with pytest.raises(Refused):
        build.mark_ready(portal, now=5)
    assert state(portal) == BUILDING
    monkeypatch.setattr(gate, "table_present", lambda site: True)
    assert build.mark_ready(portal, now=6).state == READY
    assert "marked ready by hand" in caplog.text


def test_mark_ready_refused_while_fresh_pending(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_marker(portal, BUILDING, table_created=True)
    monkeypatch.setattr(gate, "table_present", lambda site: True)
    monkeypatch.setattr(gate, "fresh_pending", lambda site: True)
    with pytest.raises(Refused):
        build.mark_ready(portal, now=5)
    assert state(portal) == BUILDING


@pytest.mark.parametrize(
    ("current", "after"),
    [(BUILDING, FAILED), (READY, READY), (NOT_BUILT, NOT_BUILT), (FAILED, FAILED)],
)
def test_mark_failed_keeps_ready(portal: Any, current: str, after: str) -> None:
    set_marker(portal, current)
    build.mark_failed(portal, reason="uid_index_missing", now=7)
    assert state(portal) == after
    if after == FAILED and current == BUILDING:
        marker = build_store.load(portal)
        assert isinstance(marker, Marker)
        assert marker.reason == "uid_index_missing"


def test_mark_failed_without_marker_does_nothing(portal: Any) -> None:
    build_store.remove(portal)
    build.mark_failed(portal, reason="x", now=1)
    assert build_store.load(portal) is None


def test_failed_build_is_not_repaired_to_ready(portal: Any) -> None:
    set_marker(portal, NOT_BUILT)
    outbox = get_outbox(portal)
    build.sync_build_state(portal, outbox, now_us=1)
    outbox.fail_build("uid_index_missing")
    build.mark_failed(portal, reason="uid_index_missing", now=2)
    assert state(portal) == FAILED
    build.sync_build_state(portal, outbox, now_us=3)
    assert state(portal) == FAILED


def test_mark_table_created(portal: Any) -> None:
    set_marker(portal, BUILDING)
    build.mark_table_created(portal)
    marker = build_store.load(portal)
    assert isinstance(marker, Marker)
    assert marker.table_created and marker.state == BUILDING
    build_store.remove(portal)
    build.mark_table_created(portal)
    assert build_store.load(portal) is None


def test_page_cache_is_purged_when_the_marker_becomes_ready(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    purged: list[Any] = []
    monkeypatch.setattr(build, "purge_page_cache", purged.append)
    outbox = get_outbox(portal)
    # Repaired by the next tick.
    set_marker(portal, BUILDING)
    build.sync_build_state(portal, outbox, now_us=5)
    assert purged == [portal]
    # Marked by the build's end.
    set_marker(portal, BUILDING)
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    assert len(purged) == 2
    # Marked by an administrator.
    set_marker(portal, BUILDING, table_created=True)
    monkeypatch.setattr(gate, "table_present", lambda site: True)
    build.mark_ready(portal, now=6)
    assert len(purged) == 3
    # Transitions that do not reach ready leave the cache alone.
    set_marker(portal, NOT_BUILT)
    build.sync_build_state(portal, outbox, now_us=7)
    build.mark_failed(portal, reason="x", now=8)
    build.reset(portal, now=9)
    assert len(purged) == 3


def test_purge_does_nothing_without_caching(portal: Any) -> None:
    # plone.app.caching is not set up in this site: no error, no effect.
    build.purge_page_cache(portal)
