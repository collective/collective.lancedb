"""Install, build, search: the whole path on a real LanceDB directory."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from plone.app.testing import logout

from collective.lancedb import reasons
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.shared import use_backend
from collective.lancedb.catalog import build
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import index as index_module
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.plone import PloneSession
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import BuildUnavailable
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


class World:
    def __init__(self, functional: Any, tmp_path: Path) -> None:
        self.portal = functional["portal"]
        self.uri = tmp_path / "lancedb"
        self.backend = EmbeddedBackend(self.uri)
        self.settings = Settings(role=Role.WRITER, uri=self.uri, client_home=tmp_path)
        self.worker = IndexWorker(
            functional["zodbDB"],
            PloneSiteSource(),
            self.settings,
            backend_for=lambda root: self.backend,
            worker_settings=WorkerSettings(batch_limit=3),
        )
        self.declared: list[str] = []

    def marker(self) -> Marker:
        transaction.begin()  # see what the worker committed
        found = build_store.load(self.portal)
        assert isinstance(found, Marker)
        return found

    def tick_until(self, state: str, limit: int = 40) -> None:
        for _ in range(limit):
            self.worker.tick()
            if self.marker().state == state:
                return
        raise AssertionError(f"the marker did not become {state}")

    def drain(self, limit: int = 20) -> None:
        for _ in range(limit):
            if not self.worker.tick():
                break
        transaction.begin()

    def search(self, text: str, *, anonymous: bool = False) -> list[str]:
        transaction.begin()
        if anonymous:
            logout()
        try:
            catalog = self.portal.portal_catalog
            return sorted(brain.getId for brain in catalog(SearchableText=text))
        finally:
            login(self.portal.aq_parent, SITE_OWNER_NAME)

    def document(self, name: str, title: str, *, publish: bool = True) -> Any:
        doc = api.content.create(
            container=self.portal, type="Document", id=name, title=title
        )
        if publish:
            api.content.transition(doc, "publish")
        transaction.commit()
        return doc


@pytest.fixture
def world(
    functional: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    login(functional["app"], SITE_OWNER_NAME)
    functional["portal"].portal_workflow.setChainForPortalTypes(
        ("Document",), ("simple_publication_workflow",)
    )
    transaction.commit()
    found = World(functional, tmp_path)
    monkeypatch.setattr(index_module, "declare", found.declared.append)
    with use_settings(found.settings), use_backend(found.backend):
        yield found
    found.backend.close()


def test_install_build_search(world: World) -> None:
    world.document("zebra", "kumquat zebra")
    world.document("plain", "plain words")
    # Before the build: nothing, and why.
    assert world.search("kumquat") == []
    assert world.declared == [reasons.NOT_BUILT]
    world.tick_until(READY)
    world.drain()
    world.declared.clear()
    assert world.search("kumquat") == ["zebra"]
    assert world.search("kumquat", anonymous=True) == ["zebra"]
    assert world.search("words") == ["plain"]
    assert world.search("nosuchword") == []
    # Titles match by substring (the body by token only).
    assert world.search("kumq") == ["zebra"]
    assert world.declared == []


def test_edit_during_build_is_not_lost(world: World) -> None:
    doc = world.document("doc", "before kumquat")
    world.document("other", "other words")
    world.worker.tick()  # asks for the build
    assert world.marker().state == "building"
    transaction.begin()
    doc = world.portal["doc"]
    doc.title = "after zebra"
    doc.reindexObject()
    transaction.commit()
    world.tick_until(READY)
    world.drain()
    assert world.search("zebra") == ["doc"]
    assert world.search("kumquat") == []


def test_failed_build_reset_and_search(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.document("zebra", "kumquat zebra")

    def unavailable(self: Any, after: Any, limit: int) -> list[str]:
        raise BuildUnavailable("uid_index_missing")

    monkeypatch.setattr(PloneSession, "build_uids", unavailable)
    world.tick_until(FAILED)
    world.declared.clear()
    assert world.search("kumquat") == []
    assert world.declared == [reasons.BUILD_FAILED]
    monkeypatch.undo()
    transaction.begin()
    build.reset(world.portal)
    transaction.commit()
    world.tick_until(READY)
    world.drain()
    assert world.search("kumquat") == ["zebra"]


def test_two_stages_with_real_lancedb(world: World) -> None:
    world.document("secret", "kumquat secret", publish=False)
    world.document("open", "kumquat open")
    world.tick_until(READY)
    world.drain()
    # A private document's word is not found by anonymous.
    assert world.search("kumquat", anonymous=True) == ["open"]
    assert world.search("kumquat") == ["open", "secret"]
    # Granted: the catalog sees it at once, the prefilter after the worker.
    transaction.begin()
    api.content.transition(world.portal["secret"], "publish")
    transaction.commit()
    assert world.search("kumquat", anonymous=True) == ["open"]
    world.drain()
    assert world.search("kumquat", anonymous=True) == ["open", "secret"]
