"""The entry points that pass SearchableText to the catalog (spec 06b section 3).

Each entry runs a search the way that entry does, as anonymous, and returns
what it showed: the ids, the response's reason header and the status.
``direct`` calls the entry's function, ``view`` goes through the view,
``http`` through the publisher.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from plone.app.testing import logout
from Testing.makerequest import makerequest
from zope.globalrequest import getRequest
from zope.globalrequest import setRequest
from zope.interface import alsoProvides

from collective.lancedb.declare import HEADER
from collective.lancedb.interfaces import ICollectiveLancedbLayer

NAMES = re.compile(r"/plone/(pub\d|private|event)\b")


@dataclass
class Answer:
    ids: list[str]
    header: str | None
    status: int
    cache_control: str | None = None

    @property
    def no_store(self) -> bool:
        return "no-store" in (self.cache_control or "")


@dataclass(frozen=True)
class Entry:
    name: str
    way: str  # direct, view or http
    run: Callable[[Any, str], Answer]
    #: Munges the text (stars, quotes): a bad expression is read as words.
    munges: bool = False
    #: The content the entry finds (the event listing finds events only).
    target: str = "pub2"

    def __str__(self) -> str:
        return f"{self.name}-{self.way}"


def ids_of(items: Any) -> list[str]:
    found = []
    for item in items:
        getter = getattr(item, "getId", None)
        found.append(getter() if callable(getter) else getter or item)
    return sorted(str(item) for item in found)


def in_request(site: Any, call: Callable[[Any, Any], Any]) -> Answer:
    """Run ``call(portal, request)`` as anonymous in a request of its own."""
    app = makerequest(site.app)
    request = app.REQUEST
    alsoProvides(request, ICollectiveLancedbLayer)
    portal = app.unrestrictedTraverse("plone")
    previous = getRequest()
    setRequest(request)
    logout()
    try:
        found = call(portal, request)
    finally:
        setRequest(previous)
    response = request.response
    return Answer(
        ids_of(found),
        response.getHeader(HEADER),
        200,
        response.getHeader("Cache-Control"),
    )


def over_http(site: Any, path: str, parse: Callable[[str], list[str]]) -> Answer:
    browser = site.browser()
    browser.addHeader("Accept", "application/json")
    browser.open(f"{site.portal.absolute_url()}/{path}")
    status = int(browser.headers["status"].split()[0])
    ids = parse(browser.contents) if status == 200 else []
    return Answer(
        sorted(ids),
        browser.headers.get(HEADER),
        status,
        browser.headers.get("Cache-Control"),
    )


def json_ids(key: str, field: str) -> Callable[[str], list[str]]:
    def parse(text: str) -> list[str]:
        items = json.loads(text)[key]
        return [str(item[field]).rstrip("/").rsplit("/", 1)[-1] for item in items]

    return parse


def html_ids(text: str) -> list[str]:
    """The ids in the search page's results list (not the navigation)."""
    start = text.find('id="search-results"')
    if start < 0:
        return []
    end = text.find("</ol>", start)
    return sorted(set(NAMES.findall(text[start : end if end > 0 else None])))


# -- the entries --------------------------------------------------------------


def search_view(site: Any, text: str) -> Answer:
    def call(portal: Any, request: Any) -> Any:
        request.form["SearchableText"] = text
        view = portal.restrictedTraverse("@@search")
        return view.results(batch=False, use_content_listing=False)

    return in_request(site, call)


def search_http(site: Any, text: str) -> Answer:
    return over_http(site, f"@@search?SearchableText={quote(text)}", html_ids)


def livesearch_http(site: Any, text: str) -> Answer:
    def parse(body: str) -> list[str]:
        try:
            items = json.loads(body).get("items", [])
            return [str(i["url"]).rstrip("/").rsplit("/", 1)[-1] for i in items]
        except ValueError:
            return html_ids(body)

    return over_http(site, f"@@ajax-search?SearchableText={quote(text)}", parse)


def rest_search_http(site: Any, text: str) -> Answer:
    return over_http(
        site, f"@search?SearchableText={quote(text)}", json_ids("items", "@id")
    )


def query_criteria(text: str) -> list[dict[str, str]]:
    return [
        {
            "i": "SearchableText",
            "o": "plone.app.querystring.operation.string.contains",
            "v": text,
        }
    ]


def collection_view(site: Any, text: str) -> Answer:
    def call(portal: Any, request: Any) -> Any:
        from plone.app.contenttypes.behaviors.collection import ICollection

        collection = portal["collection"]
        collection.query = query_criteria(text)
        return ICollection(collection).results(batch=False)

    return in_request(site, call)


def querystring_get_http(site: Any, text: str) -> Answer:
    query = quote(json.dumps({"query": query_criteria(text)}))
    return over_http(
        site, f"@querystring-search?query={query}", json_ids("items", "@id")
    )


def querystring_post_http(site: Any, text: str) -> Answer:
    browser = site.browser()
    browser.addHeader("Accept", "application/json")
    browser.post(
        f"{site.portal.absolute_url()}/@querystring-search",
        json.dumps({"query": query_criteria(text)}),
        content_type="application/json",
    )
    status = int(browser.headers["status"].split()[0])
    ids = json_ids("items", "@id")(browser.contents) if status == 200 else []
    return Answer(
        sorted(ids),
        browser.headers.get(HEADER),
        status,
        browser.headers.get("Cache-Control"),
    )


def vocabulary_http(site: Any, text: str) -> Answer:
    query = quote(json.dumps({"criteria": query_criteria(text)}))
    return over_http(
        site,
        # The attributes a widget asks for; the default ones fail to render in
        # this test site, after the search.
        f"@@getVocabulary?name=plone.app.vocabularies.Catalog&query={query}"
        f"&attributes={quote(json.dumps(['id', 'UID']))}",
        json_ids("results", "id"),
    )


def static_vocabulary_direct(site: Any, text: str) -> Answer:
    from plone.app.vocabularies.catalog import StaticCatalogVocabulary

    def call(portal: Any, request: Any) -> Any:
        vocabulary = StaticCatalogVocabulary({"portal_type": "Document"})
        return [term.value for term in vocabulary.search(text)]

    answer = in_request(site, call)
    answer.ids = sorted(name for uid in answer.ids for name in site.names_of(uid))
    return answer


def catalog_vocabulary_direct(site: Any, text: str) -> Answer:
    from plone.app.vocabularies.catalog import CatalogVocabulary

    def call(portal: Any, request: Any) -> Any:
        query = {"SearchableText": text, "portal_type": "Document"}
        return list(CatalogVocabulary.fromItems(query, portal).brains)

    return in_request(site, call)


def searchable_text_source_direct(site: Any, text: str) -> Answer:
    from plone.app.vocabularies.catalog import SearchableTextSource

    def call(portal: Any, request: Any) -> Any:
        source = SearchableTextSource(portal, base_query={"portal_type": "Document"})
        return [path.rsplit("/", 1)[-1] for path in source.search(text)]

    return in_request(site, call)


def relation_source_direct(site: Any, text: str) -> Answer:
    from plone.app.relationfield.source import CMFContentSearchSource

    def call(portal: Any, request: Any) -> Any:
        source = CMFContentSearchSource(portal)
        # The layer registers no intids: the terms are the objects.
        source.getTerm = lambda obj: obj
        return source.search(text)

    return in_request(site, call)


def similar_pages_direct(site: Any, text: str) -> Answer:
    from plone.app.redirector.browser import FourOhFourView

    def call(portal: Any, request: Any) -> Any:
        request["ACTUAL_URL"] = f"{portal.absolute_url()}/{text}"
        view = FourOhFourView(portal, request)
        return view.search_for_similar() or []

    return in_request(site, call)


def event_listing_view(site: Any, text: str) -> Answer:
    def call(portal: Any, request: Any) -> Any:
        request.form["SearchableText"] = text
        view = portal.restrictedTraverse("@@event_listing")
        events = view.events() if callable(view.events) else view.events
        # Event accessors: the id is the last part of the URL.
        return [str(event.url).rstrip("/").rsplit("/", 1)[-1] for event in events]

    return in_request(site, call)


def catalog_call_direct(site: Any, text: str) -> Answer:
    return in_request(
        site,
        lambda portal, request: portal.portal_catalog(
            SearchableText=text, portal_type="Document"
        ),
    )


def catalog_search_results_direct(site: Any, text: str) -> Answer:
    return in_request(
        site,
        lambda portal, request: portal.portal_catalog.searchResults(
            {"SearchableText": text, "portal_type": "Document"}
        ),
    )


def catalog_search_direct(site: Any, text: str) -> Answer:
    return in_request(
        site,
        lambda portal, request: portal.portal_catalog.search(
            {"SearchableText": text, "portal_type": "Document"}
        ),
    )


def api_find_direct(site: Any, text: str) -> Answer:
    from plone import api

    return in_request(
        site,
        lambda portal, request: api.content.find(
            context=portal, SearchableText=text, portal_type="Document"
        ),
    )


def query_catalog_direct(site: Any, text: str) -> Answer:
    def call(portal: Any, request: Any) -> Any:
        request.form["SearchableText"] = text
        return portal.queryCatalog(request.form)

    return in_request(site, call)


ENTRIES = [
    Entry("1", "view", search_view, munges=True),
    Entry("1", "http", search_http, munges=True),
    Entry("2", "http", livesearch_http, munges=True),
    Entry("4", "http", rest_search_http),
    Entry("5", "view", collection_view, munges=True),
    Entry("6", "http-get", querystring_get_http, munges=True),
    Entry("6", "http-post", querystring_post_http, munges=True),
    Entry("7", "http", vocabulary_http),
    Entry("8", "direct", static_vocabulary_direct),
    Entry("9", "direct", catalog_vocabulary_direct),
    Entry("10", "direct", searchable_text_source_direct, munges=True),
    Entry("11", "direct", relation_source_direct),
    Entry("13", "direct", similar_pages_direct),
    Entry("14", "view", event_listing_view, target="event"),
    Entry("15", "direct", query_catalog_direct),
    Entry("16", "direct-call", catalog_call_direct),
    Entry("16", "direct-searchResults", catalog_search_results_direct),
    Entry("16", "direct-search", catalog_search_direct),
    Entry("16", "direct-api-find", api_find_direct),
]
