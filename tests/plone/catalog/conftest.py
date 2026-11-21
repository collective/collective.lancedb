"""Fixtures for the catalog tests: a role, a fake backend behind the
search entrance, and the build marker."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from tempfile import gettempdir
from typing import Any

import pytest
from tests.versions import TEST_VERSION
from tests.versions import stamped

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of


@dataclass
class Freshness:
    state: str = "fresh"


@dataclass
class Handle:
    backend: Any
    table: Any
    site_id: str
    freshness: Freshness = field(default_factory=Freshness)


@dataclass
class Entrance:
    """Stands for ``site.open_for_search``: records the sites it was asked
    for and hands out a handle on a fake backend."""

    backend: FakeBackend
    calls: list[Any] = field(default_factory=list)
    freshness: str = "fresh"
    error: Exception | None = None

    def __call__(self, site: Any) -> Handle:
        self.calls.append(site)
        if self.error is not None:
            raise self.error
        return Handle(
            self.backend,
            active_table(site),
            site_id_of(site),
            Freshness(self.freshness),
        )


def role(kind: Role) -> Any:
    return use_settings(Settings(role=kind, uri=None, client_home=Path(gettempdir())))


@pytest.fixture
def search_role() -> Iterator[None]:
    """Searches need a writer or a reader; the layer's default is none."""
    with role(Role.WRITER):
        yield


@pytest.fixture
def entrance(monkeypatch: pytest.MonkeyPatch) -> Entrance:
    found = Entrance(FakeBackend())
    monkeypatch.setattr(gate, "_open_for_search", found)
    return found


def set_marker(site: Any, state: str, *, table_created: bool = False) -> None:
    build_store.save(site, Marker(state, table_created=table_created))


@dataclass
class Lance:
    """A portal whose SearchableText is the new index, ready, on a fake
    backend; ``declared`` lists what the index reported."""

    portal: Any
    catalog: Any
    entrance: Entrance
    declared: list[str]

    def doc(self, name: str, *, text: str = "", **kw: Any) -> str:
        from plone import api

        doc = api.content.create(self.portal, "Document", id=name, title=name, **kw)
        uid = str(doc.UID())
        self.write_row(uid)
        return uid

    def write_row(
        self,
        uid: str,
        *,
        site_id: str | None = None,
        acl: tuple[str, ...] | None = None,
    ) -> None:
        """Write the document's row to the fake backend, with the ACL the
        catalog indexed for it (as the worker would)."""
        from datetime import UTC
        from datetime import datetime

        from collective.lancedb.backend.records import DocumentRecord
        from collective.lancedb.backend.records import FilterColumns
        from collective.lancedb.backend.records import WriteBatch

        if acl is None:
            rid = self.catalog.getrid(self.catalog(UID=uid)[0].getPath())
            acl = tuple(self.catalog.getIndexDataForRID(rid)["allowedRolesAndUsers"])
        record = DocumentRecord(
            site_id or site_id_of(self.portal),
            uid,
            "0" * 15 + "1",
            "title",
            None,
            "body",
            FilterColumns(acl, None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        # The version the site holds for the document, as the worker writes.
        record = stamped(self.portal, record)
        self.entrance.backend.apply(
            active_table(self.portal),
            WriteBatch(upserts=(record,), indexed_at=datetime.now(UTC)),
        )

    def match(self, *uids: str) -> None:
        self.entrance.backend.script_matches(active_table(self.portal), uids)

    def search(self, **query: Any) -> list[str]:
        return [brain.getId for brain in self.catalog.searchResults(**query)]


@pytest.fixture
def lance(
    integration: Any,
    entrance: Entrance,
    search_role: None,
) -> Iterator[Lance]:
    from plone.app.testing import TEST_USER_ID
    from plone.app.testing import setRoles

    from collective.lancedb.catalog.build_state import READY
    from collective.lancedb.catalog.index import LanceTextIndex
    from collective.lancedb.declare import collected
    from plone import api

    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    catalog = api.portal.get_tool("portal_catalog")
    if catalog.Indexes["SearchableText"].meta_type != "LanceTextIndex":
        catalog.delIndex("SearchableText")
        catalog.addIndex("SearchableText", LanceTextIndex("SearchableText"))
    set_marker(portal, READY, table_created=True)
    entrance.backend.ensure_table(active_table(portal))
    with collected() as declared:
        yield Lance(portal, catalog, entrance, declared)


@pytest.fixture
def hybrid_login(lance: Lance) -> Iterator[None]:
    """Log in as the manager again after a test that logged out."""
    from plone.app.testing import TEST_USER_ID
    from plone.app.testing import TEST_USER_NAME
    from plone.app.testing import login
    from plone.app.testing import setRoles

    yield
    login(lance.portal, TEST_USER_NAME)
    setRoles(lance.portal, TEST_USER_ID, ["Manager"])


@pytest.fixture
def world(lance: Lance, monkeypatch: pytest.MonkeyPatch, hybrid_login: None) -> Any:
    """Four documents (see ``hybrid_world.BODIES``), embedded, two found by
    the words."""
    from .hybrid_world import BODIES
    from .hybrid_world import World

    found = World(lance, monkeypatch)
    found.add(BODIES)
    found.embed()
    found.match("kw", "mid")
    lance.declared.clear()
    return found
