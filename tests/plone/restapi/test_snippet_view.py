"""A snippet is taken from a document's text only for users who may view it.

Plone lists a document to whoever has Access contents information; View
guards its content. A document whose View is taken away (Access contents
information kept) is still listed by @lancedb-search, with its title and
description, but without a snippet of its text, in every mode, before and
after the worker took the change. A real site, the real LanceDB and the
real worker, with a fake embedding model.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.app.textfield.value import RichTextValue
from plone.testing.zope import Browser
from tests.plone.catalog.test_end_to_end import World
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.search import service as search_service
from collective.lancedb.vector import service
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import state_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

PASSWORD = "secret12"
VIEW = "View"
ACI = "Access contents information"
MODES = ("keyword", "vector", "hybrid")
#: In the hidden document's text only.
SECRET = "zircon"
#: In the hidden document's title only.
TITLE_ONLY = "quokka"


def body(*words: str, filler: int = 0) -> RichTextValue:
    text = " ".join(words) + " " + " ".join(f"filler{n}" for n in range(filler))
    return RichTextValue(f"<p>{text}</p>", "text/html", "text/x-html-safe")


class Site:
    def __init__(
        self,
        world: World,  # noqa: F811
        app: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.world = world
        self.app = app
        self.portal = world.portal
        model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=64, prefix_tokens=5
        )
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
        monkeypatch.setattr(vectorize, "shared_provider", lambda model_id, **kw: model)
        monkeypatch.setattr(service, "shared_provider", lambda model_id, **kw: model)
        monkeypatch.setenv(THREADS_ENV, "2")
        portal = self.portal
        # The term counts put the hidden document between the others.
        for name, words in (
            ("most", ["harbor"] * 6),
            ("hidden", ["harbor"] * 3 + [SECRET] * 2),
            ("least", ["harbor"]),
        ):
            doc = api.content.create(
                container=portal,
                type="Document",
                id=name,
                title=f"{name} {TITLE_ONLY}" if name == "hidden" else name,
                text=body(*words, filler=150),
            )
            api.content.transition(doc, "publish")
        portal.manage_permission(
            "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
        )
        api.user.create(email="m@example.org", username="member", password=PASSWORD)
        api.user.create(email="r@example.org", username="reader", password=PASSWORD)
        api.user.grant_roles(username="reader", obj=portal["hidden"], roles=["Reader"])
        transaction.commit()
        world.tick_until("ready")
        world.drain(limit=60)
        ensure_record(portal)
        portal.portal_registry["collective.lancedb.vector_enabled"] = True
        transaction.commit()
        for _ in range(80):
            world.worker.tick()
            transaction.begin()
            found = state_of(portal)
            if found is not None and found.state == "ready":
                break
        assert found is not None and found.state == "ready"
        self.hidden_uid = portal["hidden"].UID()

    def take(self, *permissions: str) -> None:
        """The hidden document's permissions for Manager, Site
        Administrator and Reader (its local reader) only."""
        hidden = self.portal["hidden"]
        for permission in permissions:
            hidden.manage_permission(
                permission, ["Manager", "Site Administrator", "Reader"], acquire=False
            )
        hidden.reindexObjectSecurity()
        transaction.commit()

    def settle(self) -> None:
        for _ in range(8):
            self.world.worker.tick()
        transaction.begin()

    def get(
        self, user: str | None, text: str, mode: str, **extra: Any
    ) -> tuple[str, dict[str, Any]]:
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.raiseHttpErrors = False
        if user is not None:
            password = SITE_OWNER_PASSWORD if user == SITE_OWNER_NAME else PASSWORD
            browser.addHeader("Authorization", f"Basic {user}:{password}")
        browser.addHeader("Accept", "application/json")
        query = urlencode({"q": text, "mode": mode, **extra})
        browser.open(f"{self.portal.absolute_url()}/@lancedb-search?{query}")
        transaction.begin()
        raw = browser.contents
        raw = raw.decode() if isinstance(raw, bytes) else raw
        status = int(browser.headers["status"].split()[0])
        assert status == 200, raw
        return raw, json.loads(raw)


def items(found: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["@id"].rsplit("/", 1)[-1]: item for item in found["items"]}


@pytest.fixture
def site(
    world: World,  # noqa: F811
    functional: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    yield Site(world, functional["app"], monkeypatch)


@pytest.fixture
def texts_read(site: Site, monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The uids of every read of the stored text for a snippet."""
    backend = site.world.backend
    original = backend.fetch_texts
    seen: list[set[str]] = []

    def spy(table: Any, predicate: Any, **kw: Any) -> Any:
        found = original(table, predicate, **kw)
        seen.append(set(predicate.uids or ()))
        return found

    monkeypatch.setattr(backend, "fetch_texts", spy)
    return seen


@pytest.mark.parametrize(
    "settled", [False, True], ids=["before_worker", "after_worker"]
)
def test_the_text_of_a_document_without_view_is_never_shown(
    site: Site, texts_read: list[set[str]], settled: bool
) -> None:
    site.take(VIEW)
    if settled:
        site.settle()
    for user in (None, "member"):
        for mode in MODES:
            texts_read.clear()
            raw, found = site.get(user, "harbor", mode)
            by_name = items(found)
            # Listed as Plone lists it, with its metadata.
            assert "hidden" in by_name, (user, mode)
            hidden = by_name["hidden"]
            assert hidden["title"].startswith("hidden")
            assert hidden["snippet"] is None
            assert hidden["snippet_unavailable"] == "not_viewable"
            assert SECRET not in raw, (user, mode)
            # Its text is not even read.
            assert all(site.hidden_uid not in uids for uids in texts_read)
            # The others keep their snippets of the text; in vector mode
            # these are the excerpts of their nearest chunks.
            for name in ("most", "least"):
                assert by_name[name]["snippet"] is not None, (user, mode, name)
                assert by_name[name]["snippet"]["source"] == "body"


def test_a_user_who_may_view_it_gets_its_snippet(site: Site) -> None:
    site.take(VIEW)
    site.settle()
    for mode in MODES:
        _, found = site.get("reader", "harbor", mode)
        hidden = items(found)["hidden"]
        assert hidden["snippet"] is not None, mode
        assert hidden["snippet"]["source"] == "body"
        assert hidden["snippet_unavailable"] is None


def test_a_document_without_view_and_access_is_not_listed(site: Site) -> None:
    site.take(VIEW, ACI)
    for settled in (False, True):
        if settled:
            site.settle()
        for user in (None, "member"):
            for mode in MODES:
                raw, found = site.get(user, "harbor", mode)
                assert "hidden" not in items(found), (user, mode, settled)
                assert SECRET not in raw


def test_a_title_match_gives_no_snippet_either(site: Site) -> None:
    site.take(VIEW)
    raw, found = site.get(None, TITLE_ONLY, "keyword")
    hidden = items(found)["hidden"]
    assert hidden["snippet"] is None
    assert hidden["snippet_unavailable"] == "not_viewable"
    assert SECRET not in raw


def test_the_page_keeps_its_order_and_counts(site: Site) -> None:
    site.take(VIEW)
    for mode in MODES:
        _, shown = site.get(None, "harbor", mode, b_size=2)
        _, plain = site.get(None, "harbor", mode, b_size=2, snippet=0)
        assert [i["UID"] for i in shown["items"]] == [i["UID"] for i in plain["items"]]
        assert shown.get("items_total") == plain.get("items_total")
        assert shown["has_more"] == plain["has_more"]
    _, found = site.get(None, "harbor", "keyword")
    names = [item["@id"].rsplit("/", 1)[-1] for item in found["items"]]
    # The hidden document is in the middle of the page, not moved.
    assert names.index("hidden") not in (0, len(names) - 1), names


def test_no_check_without_snippets(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(search_service, "may_view", lambda brain: calls.append(brain))
    site.take(VIEW)
    for mode in MODES:
        site.get(None, "harbor", mode, snippet=0)
    assert calls == []


def test_a_document_that_cannot_be_checked_gives_no_snippet(
    site: Site, texts_read: list[set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden = site.hidden_uid
    monkeypatch.setattr(
        search_service,
        "may_view",
        lambda brain: None if hidden == brain.UID else True,
    )
    for mode in MODES:
        texts_read.clear()
        raw, found = site.get(SITE_OWNER_NAME, "harbor", mode)
        item = items(found)["hidden"]
        assert item["snippet"] is None
        assert item["snippet_unavailable"] == "display_unavailable"
        assert all(hidden not in uids for uids in texts_read)
        assert SECRET not in raw
