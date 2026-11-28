"""The RAM cache is purged when the index becomes ready, in every process."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from zope.component.hooks import getSite
from zope.component.hooks import setSite

from collective.lancedb.catalog import build
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog import pagecache
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.indexing.events import BuildFinished
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of

from .conftest import Entrance
from .conftest import set_marker

pytestmark = pytest.mark.plone


class SpyCache:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    def invalidateAll(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> SpyCache:
    spy = SpyCache()
    monkeypatch.setattr(pagecache, "ram_cache", lambda: spy)
    monkeypatch.setattr(pagecache, "_seen", {})
    return spy


@pytest.fixture
def portal(functional: Any) -> Iterator[Any]:
    login(functional["app"], SITE_OWNER_NAME)
    portal = functional["portal"]
    previous = getSite()
    setSite(portal)
    yield portal
    setSite(previous)


def to_ready(portal: Any, how: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if how == "build_finished":
        set_marker(portal, BUILDING)
        build.on_build_finished(BuildFinished(site_id_of(portal)))
    elif how == "repair":
        set_marker(portal, BUILDING)
        build.sync_build_state(portal, get_outbox(portal), now_us=5)
    else:
        set_marker(portal, BUILDING, table_created=True)
        monkeypatch.setattr(gate, "table_present", lambda site: True)
        build.mark_ready(portal, now=6)
    found = build_store.load(portal)
    assert isinstance(found, Marker) and found.state == READY


@pytest.mark.parametrize("how", ["build_finished", "repair", "mark_ready"])
def test_ram_cache_is_purged_after_ready_commit(
    portal: Any, cache: SpyCache, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    to_ready(portal, how, monkeypatch)
    assert cache.calls == 0  # not before the commit
    transaction.commit()
    assert cache.calls == 1


def test_no_purge_when_commit_aborts(
    portal: Any, cache: SpyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    to_ready(portal, "build_finished", monkeypatch)
    transaction.abort()
    assert cache.calls == 0


def test_no_purge_without_ram_cache_utility(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pagecache, "ram_cache", lambda: None)
    to_ready(portal, "build_finished", monkeypatch)
    transaction.commit()
    transaction.begin()
    found = build_store.load(portal)
    assert isinstance(found, Marker) and found.state == READY


def test_purge_failure_does_not_fail_ready(
    portal: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = SpyCache(error=RuntimeError("down"))
    monkeypatch.setattr(pagecache, "ram_cache", lambda: broken)
    to_ready(portal, "mark_ready", monkeypatch)
    with caplog.at_level(
        logging.WARNING, logger="collective.lancedb.catalog.pagecache"
    ):
        transaction.commit()
    assert broken.calls == 1
    transaction.begin()
    found = build_store.load(portal)
    assert isinstance(found, Marker) and found.state == READY
    assert "could not be purged" in caplog.text


@pytest.fixture
def entrance(monkeypatch: pytest.MonkeyPatch) -> Entrance:
    from collective.lancedb.backend.fake import FakeBackend

    found = Entrance(FakeBackend())
    monkeypatch.setattr(gate, "_open_for_search", found)
    return found


def test_other_client_purges_when_its_gate_first_sees_ready(
    portal: Any,
    functional: Any,
    entrance: Entrance,
    search_role: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two clients: each has its own memory of states and its own RAM cache.
    seen_a: dict[str, Any] = {}
    seen_b: dict[str, Any] = {}
    cache_a, cache_b = SpyCache(), SpyCache()

    def as_client(seen: dict[str, Any], cache: SpyCache) -> None:
        monkeypatch.setattr(pagecache, "_seen", seen)
        monkeypatch.setattr(pagecache, "ram_cache", lambda: cache)

    set_marker(portal, BUILDING)
    transaction.commit()
    # Client B searches while the index is being built.
    as_client(seen_b, cache_b)
    gate.search_gate(portal)
    # Client A, on its own connection, finishes the build and commits.
    as_client(seen_a, cache_a)
    connection = functional["zodbDB"].open(transaction.TransactionManager())
    try:
        manager = connection.transaction_manager
        manager.begin()
        site_a = connection.root()["Application"]["plone"]
        previous = getSite()
        setSite(site_a)
        try:
            build.on_build_finished(BuildFinished(site_id_of(site_a)))
        finally:
            setSite(previous)
        manager.commit()
    finally:
        connection.close()
    # A purged after its own commit, on its own transaction manager.
    assert cache_a.calls == 1
    # Client B's next search sees ready: B purges its own cache, once.
    as_client(seen_b, cache_b)
    transaction.begin()
    gate.search_gate(portal)
    assert cache_b.calls == 1
    gate.search_gate(portal)
    assert cache_b.calls == 1


def test_first_sight_of_ready_does_not_purge(
    portal: Any, cache: SpyCache, entrance: Entrance, search_role: None
) -> None:
    set_marker(portal, READY, table_created=True)
    gate.search_gate(portal)
    gate.search_gate(portal)
    assert cache.calls == 0


def test_purge_again_after_reset_and_ready(
    portal: Any,
    cache: SpyCache,
    entrance: Entrance,
    search_role: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_marker(portal, BUILDING)
    gate.search_gate(portal)
    set_marker(portal, READY, table_created=True)
    gate.search_gate(portal)
    assert cache.calls == 1
    set_marker(portal, NOT_BUILT)
    gate.search_gate(portal)
    set_marker(portal, READY, table_created=True)
    # A failing purge does not change the gate's answer.
    cache.error = RuntimeError("down")
    entrance.backend.ensure_table(active_table(portal))
    answer = gate.search_gate(portal)
    assert cache.calls == 2
    assert answer.reason is None


def test_invalidate_all_clears_the_real_ram_cache(portal: Any) -> None:
    from plone.app.caching.operations.utils import PAGE_CACHE_KEY
    from plone.app.caching.operations.utils import getRAMCache

    page_cache = getRAMCache(PAGE_CACHE_KEY)
    assert page_cache is not None
    page_cache["page"] = "kept while being built"
    assert page_cache.get("page") == "kept while being built"
    pagecache.invalidate_all()
    assert page_cache.get("page") is None
