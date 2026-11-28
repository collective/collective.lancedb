"""A site for the entry-point tests: published documents, a fake backend
behind the search entrance, the marker and the role set per test."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from tempfile import gettempdir
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.app.testing import TEST_USER_ID
from plone.app.testing import login
from plone.app.testing import setRoles
from plone.testing.zope import Browser
from tests.versions import TEST_VERSION
from tests.versions import stamped
from zope.component import getGlobalSiteManager
from zope.interface import Interface

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

PUBLIC = [f"pub{n}" for n in range(5)]
PRIVATE = "private"


@dataclass
class Handle:
    backend: Any
    table: Any
    site_id: str
    freshness: Any


@dataclass
class Freshness:
    state: str = "fresh"


@dataclass
class Site:
    app: Any
    portal: Any
    backend: FakeBackend
    uids: dict[str, str]
    freshness: Freshness = field(default_factory=Freshness)
    error: Exception | None = None

    @property
    def table(self) -> Any:
        return active_table(self.portal)

    def open_for_search(self, site: Any) -> Handle:
        if self.error is not None:
            raise self.error
        return Handle(
            self.backend, active_table(site), site_id_of(site), self.freshness
        )

    def marker(self, state: str | None) -> None:
        if state is None:
            build_store.remove(self.portal)
        else:
            build_store.save(self.portal, Marker(state, table_created=True))
        transaction.commit()

    def match(self, *names: str, reason: str | None = None, error: Any = None) -> None:
        self.backend.script_matches(
            self.table, [self.uids[name] for name in names], reason=reason, error=error
        )

    def acl_of(self, name: str) -> tuple[str, ...]:
        catalog = self.portal.portal_catalog
        brain = catalog.unrestrictedSearchResults(UID=self.uids[name])[0]
        rid = brain.getRID()
        return tuple(catalog.getIndexDataForRID(rid)["allowedRolesAndUsers"])

    def write_row(self, name: str, acl: tuple[str, ...] | None = None) -> None:
        record = DocumentRecord(
            site_id_of(self.portal),
            self.uids[name],
            "0" * 15 + "1",
            name,
            None,
            "kumquat",
            FilterColumns(acl or self.acl_of(name), None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        # The version the site holds for the document, as the worker writes.
        record = stamped(self.portal, record)
        self.backend.apply(
            self.table, WriteBatch(upserts=(record,), indexed_at=datetime.now(UTC))
        )

    def browser(self, *, anonymous: bool = True) -> Browser:
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.raiseHttpErrors = False
        if not anonymous:
            browser.addHeader(
                "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
            )
        return browser

    def rest(self, path: str, *, method: str = "GET", body: Any = None) -> Any:
        browser = self.browser()
        browser.addHeader("Accept", "application/json")
        url = f"{self.portal.absolute_url()}/{path}"
        if method == "POST":
            browser.post(url, json.dumps(body), content_type="application/json")
        else:
            browser.open(url)
        return browser

    def uids_of_collection(self) -> str:
        return str(self.portal["collection"].UID())

    def settle(self) -> None:
        """Mark the outbox's work done, as a worker tick that wrote the rows
        would: the text of every row is the current one."""
        import time

        from collective.lancedb.indexing.outbox import get_outbox

        outbox = get_outbox(self.portal)
        now = time.time_ns() // 1000
        while works := outbox.claim(100, now=now):
            for work in works:
                outbox.complete(work)
        transaction.commit()

    def names_of(self, uid: str) -> list[str]:
        return [name for name, known in self.uids.items() if known == uid]

    def ids(self, items: list[dict[str, Any]]) -> list[str]:
        return sorted(item["@id"].rsplit("/", 1)[-1] for item in items)


def _registries(registry: Any) -> Iterator[Any]:
    seen: set[int] = set()
    stack = [registry]
    while stack:
        current = stack.pop()
        if id(current) not in seen:
            seen.add(id(current))
            yield current
            stack.extend(current.__bases__)


@contextmanager
def plone_search_view_first() -> Iterator[None]:
    """Let Plone's @@search view win the lookup, as it does on a site.

    plone.restapi 9 (Plone 6.0) registers its control panels for any context
    and request, one of them under the name "search". On a site both sit in
    one registry and the view, registered for the navigation root, is the
    more specific. The test layers load plone.restapi into a registry stacked
    above Plone's, and the upper registry is searched first. Registering the
    view again in the upper registry restores the site's order.

    This only affects the test layers; a site is not affected.
    """
    top = getGlobalSiteManager()
    copied = [
        registration
        for registry in _registries(top)
        if registry is not top
        for registration in registry.registeredAdapters()
        if registration.name == "search"
        and registration.provided is Interface
        and registration.required[0] is not Interface
    ]
    for registration in copied:
        top.registerAdapter(
            registration.factory,
            registration.required,
            registration.provided,
            registration.name,
        )
    try:
        yield
    finally:
        for registration in copied:
            top.unregisterAdapter(
                registration.factory,
                registration.required,
                registration.provided,
                registration.name,
            )


@pytest.fixture
def site(functional: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    app = functional["app"]
    portal = functional["portal"]
    login(app, SITE_OWNER_NAME)
    setRoles(portal, TEST_USER_ID, ["Manager"])
    api.portal.get_tool("portal_workflow").setChainForPortalTypes(
        ("Document", "Collection", "Event"), ("simple_publication_workflow",)
    )
    # plone.restapi's profile grants this; the layer does not apply it.
    portal.manage_permission(
        "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
    )
    uids: dict[str, str] = {}
    for name in [*PUBLIC, PRIVATE]:
        doc = api.content.create(portal, "Document", id=name, title=f"{name} kumquat")
        if name != PRIVATE:
            api.content.transition(doc, "publish")
        uids[name] = doc.UID()
    # The event listing finds events only.
    import pytz

    # plone.app.event's accessors expect a pytz time zone.
    start = datetime.now(pytz.utc) + timedelta(days=1)
    event = api.content.create(
        portal,
        "Event",
        id="event",
        title="event kumquat",
        start=start,
        end=start + timedelta(hours=1),
    )
    api.content.transition(event, "publish")
    uids["event"] = event.UID()
    collection = api.content.create(portal, "Collection", id="collection", title="c")
    api.content.transition(collection, "publish")
    transaction.commit()
    found = Site(app, portal, FakeBackend(), uids)
    found.backend.ensure_table(found.table)
    for name in uids:
        found.write_row(name)
    found.settle()
    build_store.save(portal, Marker(READY, table_created=True))
    transaction.commit()
    monkeypatch.setattr(gate, "_open_for_search", found.open_for_search)
    with (
        use_settings(
            Settings(role=Role.WRITER, uri=None, client_home=Path(gettempdir()))
        ),
        plone_search_view_first(),
    ):
        yield found
