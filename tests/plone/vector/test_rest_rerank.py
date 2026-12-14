"""The post-ranking hook through HTTP: @lancedb-search and the search page
of a real site, the real LanceDB and the real ranking, a fake embedding
model (see ``test_worker_to_rest``)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from typing import ClassVar
from urllib.parse import urlencode

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.testing.zope import Browser
from tests.plone.catalog.test_end_to_end import world  # noqa: F401
from tests.plone.vector.test_worker_to_rest import Flow
from tests.plone.vector.test_worker_to_rest import flow  # noqa: F401
from tests.plone.vector.test_worker_to_rest import until_ready
from zope.component import getGlobalSiteManager
from zope.interface import Interface

from collective.lancedb.interfaces import IHybridReranker
from collective.lancedb.vector import rerank as rerank_module
from collective.lancedb.vector.service import site_search_counts

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
    pytest.mark.usefixtures("site_search_counts"),
]


class Hook:
    calls: ClassVar[list[Any]] = []

    def __init__(self, site: Any, request: Any) -> None:
        pass

    def rerank(self, query: Any, candidates: Any) -> Any:
        type(self).calls.append((query, candidates))
        return [c.uid for c in candidates][::-1]


@pytest.fixture
def ready(flow: Flow) -> Iterator[Flow]:  # noqa: F811
    until_ready(flow)
    flow.portal.portal_registry["collective.lancedb.site_search_mode"] = "hybrid"
    transaction.commit()
    rerank_module.clear_rerank_counts()
    Hook.calls = []
    registry = getGlobalSiteManager()
    registry.registerAdapter(Hook, (Interface, Interface), IHybridReranker)
    yield flow
    registry.unregisterAdapter(Hook, (Interface, Interface), IHybridReranker)
    rerank_module.clear_rerank_counts()


def browser(site: Flow, *, anonymous: bool = False) -> Browser:
    found = Browser(site.app)
    found.handleErrors = False
    if not anonymous:
        found.addHeader(
            "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
        )
    return found


def rest(site: Flow, text: str, mode: str = "hybrid", **extra: Any) -> list[str]:
    found = browser(site, anonymous=extra.pop("anonymous", False))
    found.addHeader("Accept", "application/json")
    query = urlencode({"q": text, "mode": mode, **extra})
    found.open(f"{site.portal.absolute_url()}/@lancedb-search?{query}")
    transaction.begin()
    return [
        item["@id"].rsplit("/", 1)[-1] for item in json.loads(found.contents)["items"]
    ]


def test_the_hook_orders_the_rest_answer(ready: Flow) -> None:
    found = rest(ready, "harbor", b_size=100)
    ((_, candidates),) = Hook.calls
    fused = [ready.portal.portal_catalog(UID=c.uid)[0].getId for c in candidates]
    assert found == [name for name in fused[::-1] if name in found]
    assert found[0] == fused[-1]
    assert rerank_module.rerank_counts() == (1, {})


def test_vector_mode_does_not_call_the_hook(ready: Flow) -> None:
    rest(ready, "harbor", mode="vector")
    assert Hook.calls == []
    assert rerank_module.rerank_counts() == (0, {})


def test_the_rest_text_is_given_as_received(ready: Flow) -> None:
    text = '"harbor opening" OR doc01'
    rest(ready, text)
    ((query, _),) = Hook.calls
    assert query.text == text


def test_the_hook_is_given_authorized_hits_only(ready: Flow) -> None:
    """A document taken from anonymous users, before the worker updated its
    vectors (they still carry Anonymous): the final authorization drops it
    before the hook sees it."""
    from plone import api

    portal = ready.portal
    # plone.restapi's profile grants this; the test layer does not apply it.
    portal.manage_permission(
        "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
    )
    hidden = portal["doc07"]
    api.content.transition(hidden, "retract")
    transaction.commit()
    rest(ready, "doc07 harbor", anonymous=True)
    ((_, candidates),) = Hook.calls
    assert candidates
    assert hidden.UID() not in {c.uid for c in candidates}
    Hook.calls.clear()
    # Its owner is given it.
    rest(ready, "doc07 harbor")
    ((_, candidates),) = Hook.calls
    assert hidden.UID() in {c.uid for c in candidates}


def test_one_page_view_runs_the_hook_once(ready: Flow) -> None:
    """Each view of the search page (first page, second page, words with
    no keyword match, the update the page asks for by script) and each
    page of @lancedb-search runs the hook once."""
    url = ready.portal.absolute_url()
    scenes = [
        ("@@search", {"SearchableText": "harbor"}),
        ("@@search", {"SearchableText": "harbor", "b_start:int": 10}),
        ("@@search", {"SearchableText": "zqxjv"}),
        (
            "@@search",
            {
                "ajax_load": 1,
                "SearchableText": "harbor",
                "sort_on": "",
                "sort_order": "",
                "b_start:int": 0,
                "advanced_search": "False",
            },
        ),
    ]
    found = browser(ready)
    for number, (view, form) in enumerate(scenes, start=1):
        found.open(f"{url}/{view}?{urlencode(form)}")
        transaction.begin()
        assert len(Hook.calls) == number, form
        # A hybrid ranking was made for it.
        assert site_search_counts() == (number, {})
    rest(ready, "harbor")
    assert len(Hook.calls) == len(scenes) + 1
    assert rerank_module.rerank_counts() == (len(scenes) + 1, {})
