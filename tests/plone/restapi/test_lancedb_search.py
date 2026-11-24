"""@lancedb-search over HTTP."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest
import transaction
from DateTime import DateTime
from tests.versions import TEST_VERSION
from tests.versions import stamped

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.declare import HEADER
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.snippet.markup import highlight_html
from collective.lancedb.store import StoreMisconfigured
from collective.lancedb.text.fulltext import INCOMPLETE

from ..entries.conftest import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

TOP_KEYS = {
    "@id",
    "mode",
    "b_start",
    "b_size",
    "has_more",
    "items_total",
    "truncated",
    "items",
}
ITEM_KEYS = {
    "@id",
    "@type",
    "UID",
    "title",
    "description",
    "review_state",
    "snippet",
    "snippet_unavailable",
}
SNIPPET_KEYS = {
    "text",
    "source",
    "highlights",
    "matched",
    "omitted_highlights",
    "truncated_highlights",
}


def get(site: Site, query: str, *, anonymous: bool = True, path: str = "") -> Any:
    browser = site.browser(anonymous=anonymous)
    browser.addHeader("Accept", "application/json")
    browser.open(f"{site.portal.absolute_url()}{path}/@lancedb-search?{query}")
    return browser


def status(browser: Any) -> int:
    return int(browser.headers["status"].split()[0])


def body(browser: Any) -> Any:
    return json.loads(browser.contents)


def ids(browser: Any) -> list[str]:
    return [item["@id"].rsplit("/", 1)[-1] for item in body(browser)["items"]]


def test_keyword_search_returns_items_and_snippet(site: Site) -> None:
    site.match("pub2")
    browser = get(site, "q=kumquat")
    assert status(browser) == 200
    (item,) = body(browser)["items"]
    assert item["title"] == "pub2 kumquat"
    snippet = item["snippet"]
    assert snippet["matched"]
    start, end = snippet["highlights"][0]
    assert snippet["text"][start:end].lower() == "kumquat"
    assert item["snippet_unavailable"] is None


def test_response_fields_are_exactly_the_listed_ones(site: Site) -> None:
    site.match("pub2")
    data = body(get(site, "q=kumquat"))
    assert set(data) == TOP_KEYS
    (item,) = data["items"]
    assert set(item) == ITEM_KEYS
    assert set(item["snippet"]) == SNIPPET_KEYS


def test_private_document_is_not_returned_nor_read(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    original = site.backend.fetch_texts

    def spy(table: Any, predicate: Any, **kw: Any) -> Any:
        calls.append(predicate)
        return original(table, predicate, **kw)

    monkeypatch.setattr(site.backend, "fetch_texts", spy)
    site.match("private", "pub2")
    browser = get(site, "q=kumquat")
    assert ids(browser) == ["pub2"]
    assert all(site.uids["private"] not in p.uids for p in calls)


def test_expired_document(site: Site) -> None:
    doc = site.portal["pub2"]
    doc.setExpirationDate(DateTime() - 1)
    doc.reindexObject()
    transaction.commit()
    # The reindex gave a new body version: the row is written again.
    site.write_row("pub2")
    transaction.commit()
    site.match("pub2")
    assert ids(get(site, "q=kumquat")) == []
    assert ids(get(site, "q=kumquat", anonymous=False)) == ["pub2"]


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("not_built", "not_built"),
        ("failed", "build_failed"),
        ("unavailable", "lance_unavailable"),
        ("misconfigured", "store_misconfigured"),
        ("error", "lance_error"),
        ("incomplete", "incomplete"),
        ("role_none", "role_none"),
    ],
)
def test_unavailable_states_give_503_and_reason(
    site: Site, state: str, reason: str
) -> None:
    site.match("pub2")
    if state == "not_built":
        site.marker("not_built")
    elif state == "failed":
        site.marker("failed")
    elif state == "unavailable":
        site.error = BackendUnavailable("x")
    elif state == "misconfigured":
        site.error = StoreMisconfigured("x")
    elif state == "error":
        site.match("pub2", error=BackendReadError("x"))
    elif state == "incomplete":
        site.match("pub2", reason=INCOMPLETE)
    if state == "role_none":
        from pathlib import Path
        from tempfile import gettempdir

        with use_settings(
            Settings(role=Role.NONE, uri=None, client_home=Path(gettempdir()))
        ):
            browser = get(site, "q=kumquat")
    else:
        browser = get(site, "q=kumquat")
    assert status(browser) == 503
    assert body(browser) == {
        "error": {
            "type": "ServiceUnavailable",
            "message": "Full-text search is not available.",
            "reason": reason,
        }
    }


@pytest.mark.parametrize(
    ("text", "reason"), [("NOT a", "parse_error"), ("a ? b", "unsupported_syntax")]
)
def test_bad_expression_gives_400(site: Site, text: str, reason: str) -> None:
    site.match("pub2")
    browser = get(site, f"q={quote(text)}")
    assert status(browser) == 400
    assert body(browser)["error"]["reason"] == reason
    # Plone's own @search answers the same expression with 200 and no items.
    browser = site.rest(f"@search?SearchableText={quote(text)}")
    assert browser.headers["status"].startswith("200")
    assert json.loads(browser.contents)["items"] == []


@pytest.mark.parametrize(
    "extra",
    [
        "show_inactive=1",
        "sort_on=Date",
        "allowedRolesAndUsers=Manager",
        "foo=1",
        "_=123",
        "SearchableText=kumquat",
    ],
)
def test_unknown_or_control_argument_gives_400(site: Site, extra: str) -> None:
    site.match("pub2")
    browser = get(site, f"q=kumquat&{extra}")
    assert status(browser) == 400
    assert body(browser)["error"]["reason"] == "invalid_request"


def test_400_names_the_refused_arguments_not_their_values(site: Site) -> None:
    site.match("pub2")
    browser = get(site, "q=kumquat&foo=valueone&bar=valuetwo")
    assert status(browser) == 400
    error = body(browser)["error"]
    assert (error["type"], error["reason"]) == ("BadRequest", "invalid_request")
    assert browser.headers["Cache-Control"] == "no-store"
    message = error["message"]
    assert "bar, foo" in message
    assert "valueone" not in json.dumps(body(browser))
    assert "valuetwo" not in json.dumps(body(browser))
    assert "use q" not in message


def test_400_for_searchabletext_says_use_q(site: Site) -> None:
    site.match("pub2")
    browser = get(site, "q=kumquat&SearchableText=valueone")
    assert status(browser) == 400
    message = body(browser)["error"]["message"]
    assert "SearchableText" in message
    assert "use q" in message
    assert "valueone" not in json.dumps(body(browser))


def test_400_names_at_most_ten_short_names(site: Site) -> None:
    site.match("pub2")
    names = [f"{chr(97 + n)}{'x' * 80}" for n in range(12)]
    browser = get(site, "q=kumquat&" + "&".join(f"{name}=1" for name in names))
    assert status(browser) == 400
    message = body(browser)["error"]["message"]
    listed, left_out = message.split(": ", 1)[1].removesuffix(".").split(" and ")
    shown = listed.split(", ")
    # Ten names, each cut with a mark, and how many were left out.
    assert len(shown) == 10
    assert left_out == "2 more"
    assert all(len(name) == 53 and name.endswith("...") for name in shown)
    assert "x" * 50 not in message


def test_use_q_is_said_also_when_searchabletext_is_left_out(site: Site) -> None:
    site.match("pub2")
    # Upper case sorts first: SearchableText comes eleventh.
    names = [f"A{n:02d}" for n in range(10)] + ["SearchableText"]
    browser = get(site, "q=kumquat&" + "&".join(f"{name}=1" for name in names))
    message = body(browser)["error"]["message"]
    assert "SearchableText" not in message.split(": ", 1)[1].split(" and ")[0]
    assert "use q" in message


def test_400_with_odd_names_is_still_json(site: Site) -> None:
    from urllib.parse import quote

    site.match("pub2")
    odd = 'a"b<c>\nd'
    browser = get(site, f"q=kumquat&{quote(odd)}=valueone")
    assert status(browser) == 400
    error = body(browser)["error"]
    assert odd in error["message"]
    assert error["reason"] == "invalid_request"
    assert "valueone" not in json.dumps(body(browser))


INVALID = "The search request has an argument that is not accepted"


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("q=", "q is required"),
        ("q=kumquat&b_size=valueone", "b_size must be an integer"),
        ("q=kumquat&b_start=valueone", "b_start must be an integer"),
        ("q=kumquat&b_size=0", "b_size must be an integer from 1 to 100"),
        ("q=kumquat&b_start=-1", "b_start must be an integer from 0 to 1000"),
        ("q=kumquat&mode=valueone", "unknown mode"),
        ("q=kumquat&path=valueone", "path must start with /"),
        ("q=kumquat&path.depth=valueone", "path.depth must be an integer"),
        ("q=kumquat&q=valueone", "q takes one value"),
        (
            "q=kumquat&portal_type.query:record=valueone",
            "filter 'portal_type' takes a string or a list of strings",
        ),
        ("q=%21%21%21", "the search text has no word"),
        (
            "q=kumquat&effective.query=valueone",
            "effective.query must be an ISO 8601 date",
        ),
        (
            "q=kumquat&effective.query=0900-01-01",
            "effective.query is outside the dates that are indexed",
        ),
        ("q=kumquat&effective.range=min", "effective.range needs effective.query"),
        (
            "q=kumquat&effective.query=2026-01-01&effective.range=valueone",
            "effective.range takes min, max or min:max",
        ),
        (
            "q=kumquat&effective.query:list=2026-01-01&effective.query:list="
            "2026-01-02&effective.query:list=2026-01-03",
            "effective.query takes one or two dates",
        ),
    ],
)
def test_400_says_why_without_the_value(site: Site, query: str, reason: str) -> None:
    site.match("pub2")
    browser = get(site, query)
    assert status(browser) == 400
    error = body(browser)["error"]
    assert (error["type"], error["reason"]) == ("BadRequest", "invalid_request")
    assert error["message"].startswith(f"{INVALID}: {reason}")
    assert error["message"].endswith(".")
    assert "valueone" not in json.dumps(body(browser))
    assert browser.headers["Cache-Control"] == "no-store"


def test_accepted_arguments_are_not_refused(site: Site) -> None:
    site.match("pub2")
    browser = get(site, "q=kumquat&portal_type=Document&b_size=5&snippet=0")
    assert status(browser) == 200


@pytest.mark.parametrize(
    "query", ["portal_type.not=Folder", "path.query=/plone", "b_size=abc", "q="]
)
def test_filter_value_shapes(site: Site, query: str) -> None:
    site.match("pub2")
    browser = get(site, f"q=kumquat&{query}" if not query.startswith("q=") else query)
    assert status(browser) == 400


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_vector_mode_turned_off_gives_501(
    site: Site, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import vectorize

    # With the extra, whether this environment has it or not: the setting
    # (off by default) is what refuses.
    monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
    site.match("pub2")
    browser = get(site, f"q=kumquat&mode={mode}")
    assert status(browser) == 501
    assert body(browser)["error"] == {
        "type": "NotImplemented",
        "message": "This search mode is not offered by this site.",
        "reason": "vector_disabled",
    }


def test_vector_mode_without_the_extra_gives_501(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import vectorize

    monkeypatch.setattr(vectorize, "fastembed_available", lambda: False)
    browser = get(site, "q=kumquat&mode=vector")
    assert status(browser) == 501
    assert body(browser)["error"]["reason"] == "vector_not_installed"


def stub_ranking(
    site: Site, monkeypatch: pytest.MonkeyPatch, *, refusal: str | None = None
) -> None:
    from collective.lancedb.search.service import SearchUnavailable
    from collective.lancedb.security.authorizer import AuthorizedHit
    from collective.lancedb.vector import service as vector_service
    from collective.lancedb.vector.service import RankedHits

    def ranked_hits(handle: Any, catalog: Any, *args: Any) -> RankedHits:
        if refusal is not None:
            raise SearchUnavailable(refusal)
        hits = []
        for name in ("pub2", "pub1"):
            (brain,) = catalog.unrestrictedSearchResults(UID=site.uids[name])
            hits.append(AuthorizedHit(site.uids[name], brain))
        return RankedHits(tuple(hits), {}, truncated=True)

    monkeypatch.setattr(vector_service, "ranked_hits", ranked_hits)


def test_vector_mode_answers_without_a_total(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_ranking(site, monkeypatch)
    browser = get(site, "q=kumquat&mode=hybrid&b_size=1&snippet=0")
    assert status(browser) == 200
    found = body(browser)
    assert found["mode"] == "hybrid"
    assert found["items_total"] is None
    assert found["has_more"] is True
    assert found["truncated"] is True
    assert site.ids(found["items"]) == ["pub2"]


@pytest.mark.parametrize("query", ["b_start=90&b_size=11", "b_start=100&b_size=1"])
def test_vector_mode_deeper_than_100_gives_400(
    site: Site, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    stub_ranking(site, monkeypatch)
    browser = get(site, f"q=kumquat&mode=vector&{query}")
    assert status(browser) == 400
    assert body(browser)["error"]["reason"] == "invalid_request"
    assert body(browser)["error"]["message"] == (
        f"{INVALID}: vector and hybrid search return the first 100 results "
        "only: b_start + b_size must not exceed 100."
    )


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("chunks_not_built", 503),
        ("model_mismatch", 503),
        ("embedding_unavailable", 503),
        ("query_too_long", 503),
        ("unsupported_syntax", 400),
    ],
)
def test_vector_refusals_give_their_status(
    site: Site, monkeypatch: pytest.MonkeyPatch, reason: str, code: int
) -> None:
    stub_ranking(site, monkeypatch, refusal=reason)
    browser = get(site, "q=kumquat&mode=vector")
    assert status(browser) == code
    assert body(browser)["error"]["reason"] == reason


def test_filters_and_path(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    from plone.app.testing import SITE_OWNER_NAME
    from plone.app.testing import login
    from Products.CMFPlone.CatalogTool import CatalogTool

    from plone import api

    login(site.app, SITE_OWNER_NAME)
    api.portal.get_tool("portal_workflow").setChainForPortalTypes(
        ("Folder",), ("simple_publication_workflow",)
    )
    folder = api.content.create(site.portal, "Folder", id="deep", title="deep")
    api.content.transition(folder, "publish")
    inner = api.content.create(folder, "Document", id="inner", title="inner kumquat")
    api.content.transition(inner, "publish")
    transaction.commit()
    site.uids["inner"] = inner.UID()
    site.write_row("inner")
    site.settle()
    site.match("pub2", "inner", "event")
    calls: list[Any] = []
    original = CatalogTool.searchResults

    def spy(self: Any, query: Any = None, **kw: Any) -> Any:
        if "SearchableText" in kw:
            calls.append(kw)
        return original(self, query, **kw)

    monkeypatch.setattr(CatalogTool, "searchResults", spy)
    assert sorted(ids(get(site, "q=kumquat&portal_type=Document"))) == [
        "inner",
        "pub2",
    ]
    assert ids(get(site, "q=kumquat&portal_type=Event")) == ["event"]
    assert ids(get(site, "q=kumquat&path=/deep")) == ["inner"]
    assert sorted(ids(get(site, "q=kumquat&path=/&path.depth=1"))) == [
        "event",
        "pub2",
    ]
    calls.clear()
    # Called on the deep folder: only what is below it, one catalog call.
    assert ids(get(site, "q=kumquat", path="/deep")) == ["inner"]
    assert len(calls) == 1
    assert calls[0]["path"] == "/plone/deep"
    assert ids(get(site, "q=kumquat&review_state=private")) == []


def test_paging_total_and_has_more(site: Site) -> None:
    site.match("pub0", "pub1", "pub2", "pub3", "pub4")
    first = body(get(site, "q=kumquat&b_size=2"))
    assert (first["items_total"], first["has_more"], len(first["items"])) == (
        5,
        True,
        2,
    )
    last = body(get(site, "q=kumquat&b_start=4&b_size=2"))
    assert (last["has_more"], len(last["items"])) == (False, 1)
    assert status(get(site, "q=kumquat&b_size=101")) == 400
    assert status(get(site, "q=kumquat&b_start=1001")) == 400


def test_xss_text_stays_plain(site: Site) -> None:
    site.write_row("pub2")
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.backend.records import DocumentRecord
    from collective.lancedb.backend.records import FilterColumns
    from collective.lancedb.backend.records import WriteBatch
    from collective.lancedb.site import site_id_of

    record = DocumentRecord(
        site_id_of(site.portal),
        site.uids["pub2"],
        "0" * 15 + "2",
        "pub2",
        None,
        '<script>alert("x")</script> kumquat',
        FilterColumns(site.acl_of("pub2"), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )
    record = stamped(site.portal, record)
    site.backend.apply(
        site.table, WriteBatch(upserts=(record,), indexed_at=datetime.now(UTC))
    )
    site.match("pub2")
    browser = get(site, f"q={quote('kumquat')}")
    (item,) = body(browser)["items"]
    snippet = item["snippet"]
    assert "<script>" in snippet["text"]  # plain text, as written
    assert "<mark>" not in json.dumps(body(browser))
    html = highlight_html(snippet["text"], [tuple(r) for r in snippet["highlights"]])
    assert "<script>" not in html
    assert "<mark>" in html


def test_no_store(site: Site) -> None:
    site.match("pub2")
    assert "no-store" in get(site, "q=kumquat").headers["Cache-Control"]
    assert HEADER not in get(site, "q=kumquat").headers


def test_service_is_layer_bound(integration: Any) -> None:
    from zope.component import queryMultiAdapter
    from zope.interface import noLongerProvides

    from collective.lancedb.interfaces import ICollectiveLancedbLayer

    portal = integration["portal"]
    request = integration["request"]
    noLongerProvides(request, ICollectiveLancedbLayer)
    assert (
        queryMultiAdapter(
            (portal, request), name="GET_application_json_@lancedb-search"
        )
        is None
    )


def test_site_root_hit_has_null_for_missing_metadata(site: Site) -> None:
    # The site root is indexed too; its brain has no review state (the
    # catalog's Missing.Value), which JSON cannot hold.
    site.uids["root"] = site.portal.UID()
    site.write_row("root", acl=("Anonymous",))
    site.match("root", "pub2")
    browser = get(site, "q=kumquat&snippet=0")
    assert status(browser) == 200
    items = body(browser)["items"]
    root = next(item for item in items if item["UID"] == site.portal.UID())
    assert root["review_state"] is None
