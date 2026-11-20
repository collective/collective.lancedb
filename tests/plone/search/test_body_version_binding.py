"""A snippet never shows a text version the reader could not read (07-F1).

The sequence: a private document is indexed with a secret in its text; the
text is changed and its write fails (dead); a new reader is granted access.
The write side keeps the row's ACL as it was until the text is written
again; the read side shows no snippet while the text write has not
succeeded, or while a restarted build runs.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.contenttypes.interfaces import IDocument
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from plone.app.textfield.value import RichTextValue
from plone.indexer.decorator import indexer
from plone.testing.zope import Browser
from Products.ZCatalog.interfaces import IZCatalog
from tests.versions import TEST_VERSION
from zope.component import getGlobalSiteManager

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.shared import use_backend
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from collective.lancedb.security.current import current_versions
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

SECRET = "s3cr3t"
PASSWORD = "secret-password-1"
NEW = "newreader"
OLD = "oldreader"


@indexer(IDocument)
def broken_text(obj: Any) -> str:
    raise RuntimeError("the text cannot be extracted")


class World:
    def __init__(
        self, functional: Any, backend: Any, tmp_path: Path, kind: str
    ) -> None:
        self.app = functional["app"]
        self.portal = functional["portal"]
        self.backend = backend
        self.kind = kind
        self.settings = Settings(
            role=Role.WRITER, uri=tmp_path / "lancedb", client_home=tmp_path
        )
        self.db = functional["zodbDB"]
        self.uid = ""
        self.other = ""
        self.fetch_calls: list[Predicate] = []
        self._worker: IndexWorker | None = None
        self._batch_limit = 50

    def worker(self) -> IndexWorker:
        """One worker: a second one would wait for the first one's lease."""
        if self._worker is None:
            self._worker = IndexWorker(
                self.db,
                PloneSiteSource(),
                self.settings,
                backend_for=lambda root: self.backend,
                worker_settings=WorkerSettings(
                    max_attempts=1, batch_limit=self._batch_limit
                ),
            )
        return self._worker

    def set_batch_limit(self, limit: int) -> None:
        """A worker with another batch limit; the old one gives its lease back."""
        if self._worker is not None:
            self._worker.stop()
            self._worker = None
        self._batch_limit = limit

    def drain(self, limit: int = 30) -> None:
        worker = self.worker()
        for _ in range(limit):
            if not worker.tick():
                break
        transaction.begin()

    def tick_until_ready(self) -> None:
        worker = self.worker()
        for _ in range(40):
            worker.tick()
            transaction.begin()
            marker = build_store.load(self.portal)
            if isinstance(marker, Marker) and marker.state == READY:
                break
        self.drain()

    @property
    def table(self) -> Any:
        return active_table(self.portal)

    def script(self) -> None:
        if isinstance(self.backend, FakeBackend):
            # The fake has no full-text index: it matches the document.
            self.backend.script_matches(self.table, [self.uid, self.other])

    def rows_for(self, user: str) -> dict[str, Any]:
        """What the backend returns to ``user``'s token for the document."""
        predicate = Predicate(
            site_id_of(self.portal),
            Tokens((f"user:{user}",)),
            ANY_TIME,
            uids=(self.uid,),
        )
        transaction.begin()
        # The rows a search may use for the user: the site's own versions.
        found: dict[str, Any] = self.backend.fetch_texts(
            self.table, predicate, current=current_versions(self.portal)
        )
        return found

    def search(self, user: str, text: str = "zebra") -> dict[str, Any]:
        self.script()
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.raiseHttpErrors = False
        browser.addHeader("Authorization", f"Basic {user}:{PASSWORD}")
        browser.addHeader("Accept", "application/json")
        browser.open(f"{self.portal.absolute_url()}/@lancedb-search?q={text}")
        assert browser.headers["status"].startswith("200"), browser.contents
        found: dict[str, Any] = json.loads(browser.contents)
        return found

    def unsettled(self) -> frozenset[str]:
        transaction.begin()
        return get_outbox(self.portal).body_unsettled([self.uid])

    def edit_text(self, html: str) -> None:
        transaction.begin()
        doc = self.portal["doc"]
        doc.text = RichTextValue(html, "text/html", "text/x-html-safe")
        doc.reindexObject()
        transaction.commit()

    def grant(self, user: str) -> None:
        transaction.begin()
        api.user.grant_roles(username=user, obj=self.portal["doc"], roles=["Reader"])
        self.portal["doc"].reindexObjectSecurity()
        transaction.commit()

    def break_extraction(self) -> None:
        getGlobalSiteManager().registerAdapter(
            broken_text, (IDocument, IZCatalog), name="SearchableText"
        )

    def fix_extraction(self) -> None:
        getGlobalSiteManager().unregisterAdapter(
            broken_text, (IDocument, IZCatalog), name="SearchableText"
        )


@pytest.fixture(params=["fake", pytest.param("embedded", marks=pytest.mark.lancedb)])
def world(
    request: pytest.FixtureRequest,
    functional: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[World]:
    from collective.lancedb.backend.embedded import EmbeddedBackend

    kind = request.param
    backend = FakeBackend() if kind == "fake" else EmbeddedBackend(tmp_path / "lancedb")
    found = World(functional, backend, tmp_path, kind)
    original = backend.fetch_texts

    def spy(table: Any, predicate: Predicate, **kw: Any) -> Any:
        found.fetch_calls.append(predicate)
        return original(table, predicate, **kw)

    monkeypatch.setattr(backend, "fetch_texts", spy)
    login(found.app, SITE_OWNER_NAME)
    portal = found.portal
    portal.manage_permission(
        "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
    )
    for user in (NEW, OLD):
        api.user.create(email=f"{user}@example.org", username=user, password=PASSWORD)
    api.portal.get_tool("portal_workflow").setChainForPortalTypes(
        ("Document",), ("simple_publication_workflow",)
    )
    doc = api.content.create(
        portal,
        "Document",
        id="doc",
        title="zebra report",
        text=RichTextValue(
            f"<p>The {SECRET} plans</p>", "text/html", "text/x-html-safe"
        ),
    )
    api.user.grant_roles(username=OLD, obj=doc, roles=["Reader"])
    doc.reindexObjectSecurity()
    found.uid = doc.UID()
    # A settled document both readers see: the page is not all unsettled.
    other = api.content.create(
        portal,
        "Document",
        id="other",
        title="zebra other",
        text=RichTextValue("<p>other plans</p>", "text/html", "text/x-html-safe"),
    )
    for user in (NEW, OLD):
        api.user.grant_roles(username=user, obj=other, roles=["Reader"])
    other.reindexObjectSecurity()
    found.other = other.UID()
    transaction.commit()
    with use_settings(found.settings), use_backend(backend):
        found.tick_until_ready()
        yield found
    # Unregistering an adapter that is not registered does nothing.
    found.fix_extraction()
    found.set_batch_limit(50)  # gives the lease back
    if kind == "embedded":
        backend.close()


def dead_after_edit(world: World) -> None:
    """The text changes to a version without the secret; its write fails."""
    world.break_extraction()
    world.edit_text("<p>The public plans</p>")
    world.drain()
    assert world.uid in world.unsettled()


def item_of(world: World, found: dict[str, Any]) -> dict[str, Any] | None:
    items = [item for item in found["items"] if item["UID"] == world.uid]
    return items[0] if items else None


def reconcile(world: World) -> None:
    """Run the worker until a reconciliation pass has gone over the site."""
    import dataclasses

    worker = world.worker()
    worker.worker_settings = dataclasses.replace(
        worker.worker_settings, reconcile_interval=0.0
    )
    for _ in range(5):
        worker.tick()
    world.drain()


def no_secret(world: World, found: dict[str, Any]) -> None:
    assert SECRET not in json.dumps(found)
    item = item_of(world, found)
    if item is not None:
        assert item["snippet"] is None
        assert item["snippet_unavailable"] == "display_unavailable"


def test_old_private_body_is_not_shown_after_dead_upsert_and_grant(
    world: World,
) -> None:
    dead_after_edit(world)
    world.grant(NEW)
    world.drain()
    no_secret(world, world.search(NEW))
    # Write side: the row's ACL was not widened to the new reader.
    assert world.rows_for(NEW) == {}


def test_read_side_refuses_display_while_body_is_unsettled(world: World) -> None:
    dead_after_edit(world)
    world.grant(NEW)
    world.drain()
    # The write side's guard is removed by hand: the old row gets the token.
    world.backend.apply(
        world.table,
        WriteBatch(
            filter_updates=(
                FilterUpdate(
                    site_id_of(world.portal),
                    world.uid,
                    f"{time.time_ns():016x}"[-16:],
                    FilterColumns(
                        (f"user:{NEW}", f"user:{OLD}", "Manager"), None, None
                    ),
                ),
            ),
            indexed_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
        ),
    )
    world.fetch_calls.clear()
    found = world.search(NEW)
    # The widened row holds an older body than the current version: no
    # search uses it (spec 11, R0), so the document is not found at all.
    assert item_of(world, found) is None
    no_secret(world, found)
    assert all(world.uid not in (p.uids or ()) for p in world.fetch_calls)


def test_old_body_word_does_not_match_for_the_new_reader(world: World) -> None:
    dead_after_edit(world)
    world.grant(NEW)
    world.drain()
    assert item_of(world, world.search(NEW, SECRET)) is None
    login(world.portal, NEW)
    try:
        found = world.portal.portal_catalog(SearchableText=SECRET)
        assert world.uid not in [brain.UID for brain in found]
    finally:
        login(world.app, SITE_OWNER_NAME)


def test_snippet_comes_back_after_the_body_write_succeeds(world: World) -> None:
    dead_after_edit(world)
    world.grant(NEW)
    world.drain()
    world.fix_extraction()
    transaction.begin()
    get_outbox(world.portal).requeue_dead(now=time.time_ns() // 1000, limit=100)
    transaction.commit()
    world.drain()
    assert world.unsettled() == frozenset()
    found = world.search(NEW)
    item = item_of(world, found)
    assert item is not None and item["snippet"] is not None
    assert "public" in item["snippet"]["text"]
    assert SECRET not in json.dumps(found)


def test_normal_latest_body_has_a_snippet(world: World) -> None:
    world.grant(NEW)
    world.drain()
    found = world.search(NEW, "plans")
    item = item_of(world, found)
    assert item is not None and item["snippet"] is not None
    assert item["snippet"]["matched"]


def test_previous_reader_gets_no_snippet_while_unsettled(world: World) -> None:
    dead_after_edit(world)
    found = world.search(OLD)
    # Until its body write succeeds, the edited document is out of the
    # search for every reader (spec 11, R0): its row holds an older body.
    assert item_of(world, found) is None
    no_secret(world, found)


def test_grant_during_reingest_does_not_widen_old_rows(world: World) -> None:
    from collective.lancedb.backend.records import DocumentRecord

    # The text was changed and written: the row holds the public version.
    world.edit_text("<p>The public plans</p>")
    world.drain()
    # The row goes back to the old version and the old ACL (a restored
    # directory), and the re-ingest build starts.
    old = DocumentRecord(
        site_id_of(world.portal),
        world.uid,
        "0" * 15 + "1",
        "zebra report",
        "",
        f"zebra report The {SECRET} plans",
        FilterColumns((f"user:{OLD}", "Manager"), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )
    world.backend.delete_rows(world.table, [world.uid])
    world.backend.apply(
        world.table,
        WriteBatch(
            upserts=(old,),
            indexed_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
        ),
    )
    transaction.begin()
    get_outbox(world.portal).request_build(now=time.time_ns() // 1000, restart=True)
    transaction.commit()
    world.grant(NEW)
    # One tick at a time with room for one job: the grant is taken while the
    # build still runs.
    world.set_batch_limit(1)
    world.worker().tick()
    transaction.begin()
    # The restored row holds an older body version than the document's: no
    # search uses it, whatever ACL it was given (spec 11, R0).
    for row in world.rows_for(NEW).values():
        assert SECRET not in row.body
    no_secret(world, world.search(OLD))
    no_secret(world, world.search(NEW))
    world.set_batch_limit(50)
    world.drain()
    # A row the build could not replace (the grant's generation is newer)
    # still holds the older body: a reconciliation pass writes it again.
    reconcile(world)
    transaction.begin()
    found = world.search(NEW)
    item = item_of(world, found)
    assert item is not None and item["snippet"] is not None
    assert SECRET not in json.dumps(found)


def test_unreadable_outbox_disables_display(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.grant(NEW)
    world.drain()

    def broken(self: Any, uids: Any) -> Any:
        raise RuntimeError("cannot read")

    monkeypatch.setattr(Outbox, "body_unsettled", broken)
    found = world.search(NEW, "plans")
    assert item_of(world, found) is not None
    no_secret(world, found)
    # Nothing is shown for any document when the check cannot be made.
    assert all(item["snippet"] is None for item in found["items"])
