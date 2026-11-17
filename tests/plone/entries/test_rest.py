"""The status of Plone's REST searches (option a'): 503 when full-text
search is not available, 200 with no items otherwise."""

from __future__ import annotations

import json
from typing import Any

import pytest
from zope.component import queryMultiAdapter
from zope.globalrequest import getRequest
from zope.globalrequest import setRequest
from zope.interface import noLongerProvides

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.declare import HEADER
from collective.lancedb.declare import declare
from collective.lancedb.interfaces import ICollectiveLancedbLayer
from collective.lancedb.restapi import status
from collective.lancedb.restapi.status import reply_with_status
from collective.lancedb.restapi.status import status_for
from collective.lancedb.text.fulltext import INCOMPLETE

from .conftest import Site

pytestmark = [
    pytest.mark.plone,
    # Plone's own templates call a deprecated helper.
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

STATUS_TABLE: list[tuple[tuple[str, ...], bool, tuple[int, str] | None]] = [
    ((), False, None),
    ((), True, None),
    (("not_built",), False, (503, "not_built")),
    (("not_built",), True, (503, "not_built")),
    (("store_misconfigured",), False, (503, "store_misconfigured")),
    (("incomplete",), False, (503, "incomplete")),
    (("index_not_replaced",), True, (503, "index_not_replaced")),
    (("parse_error",), False, None),
    (("parse_error",), True, (400, "parse_error")),
    (("unsupported_syntax", "lance_error"), True, (503, "lance_error")),
    (("acl_unreadable",), False, None),
    (("stale_index",), False, None),
    (("stale_index",), True, None),
    (("stale_index", "parse_error"), True, (400, "parse_error")),
]


@pytest.mark.parametrize(("found", "strict", "expected"), STATUS_TABLE, ids=repr)
def test_status_for_table(
    found: tuple[str, ...], strict: bool, expected: tuple[int, str] | None
) -> None:
    assert status_for(found, strict_syntax=strict) == expected


def test_notice_does_not_change_status() -> None:
    assert status_for(("stale_index",), strict_syntax=False) is None
    assert status_for(("stale_index",), strict_syntax=True) is None


def search(site: Site, text: str, method: str = "search") -> Any:
    if method == "search":
        return site.rest(f"@search?SearchableText={text}")
    query = {
        "query": [
            {
                "i": "SearchableText",
                "o": "plone.app.querystring.operation.string.contains",
                "v": text,
            }
        ]
    }
    if method == "querystring-get":
        return site.rest(f"@querystring-search?query={json.dumps(query)}")
    return site.rest("@querystring-search", method="POST", body=query)


METHODS = ["search", "querystring-get", "querystring-post"]


def body(browser: Any) -> Any:
    return json.loads(browser.contents)


@pytest.mark.parametrize("method", METHODS)
def test_rest_status(site: Site, method: str) -> None:
    # A normal hit.
    site.match("pub0")
    browser = search(site, "kumquat", method)
    assert browser.headers["status"].startswith("200")
    assert site.ids(body(browser)["items"]) == ["pub0"]
    assert HEADER not in browser.headers
    # A normal empty answer.
    site.match()
    browser = search(site, "kumquat", method)
    assert browser.headers["status"].startswith("200")
    assert body(browser)["items"] == []
    assert HEADER not in browser.headers
    # Not built: 503.
    site.marker("not_built")
    browser = search(site, "kumquat", method)
    assert browser.headers["status"].startswith("503")
    assert body(browser)["error"]["reason"] == "not_built"
    site.marker("ready")
    # Incomplete: 503, never a normal empty answer.
    site.match("pub0", reason=INCOMPLETE)
    browser = search(site, "kumquat", method)
    assert browser.headers["status"].startswith("503")
    site.match("pub0")
    # A stale reader answers, with a notice.
    site.freshness.state = "stale"
    browser = search(site, "kumquat", method)
    assert browser.headers["status"].startswith("200")
    assert site.ids(body(browser)["items"]) == ["pub0"]
    assert browser.headers[HEADER] == "stale_index"


def test_rest_status_of_a_bad_expression(site: Site) -> None:
    # @search passes the expression as typed: 200, no items, the header.
    site.match("pub0")
    browser = search(site, "NOT kumquat")
    assert browser.headers["status"].startswith("200")
    assert body(browser)["items"] == []
    assert browser.headers[HEADER] == "parse_error"


def test_rest_error_body_has_no_counts_or_uids(site: Site) -> None:
    site.match("pub0", error=BackendReadError("x"))
    browser = search(site, "kumquat")
    assert browser.headers["status"].startswith("503")
    assert body(browser) == {
        "error": {
            "type": "ServiceUnavailable",
            "message": "Full-text search is not available.",
            "reason": "lance_error",
        }
    }


@pytest.mark.parametrize("state", ["not_built", "parse_error"])
def test_rest_headers_survive_the_error_response(site: Site, state: str) -> None:
    site.match("pub0")
    if state == "not_built":
        site.marker("not_built")
        browser = search(site, "kumquat")
    else:
        browser = search(site, "NOT kumquat")
    assert browser.headers[HEADER] == state
    assert "no-store" in browser.headers["Cache-Control"]


def test_rest_status_ignores_earlier_auxiliary_failures(integration: Any) -> None:
    request = integration["request"]
    previous = getRequest()
    setRequest(request)
    try:
        declare("not_built")  # an auxiliary search earlier in the request

        class Service:
            pass

        service = Service()
        service.request = request  # type: ignore[attr-defined]
        result = reply_with_status(service, lambda: {"items": ["ok"]})
    finally:
        setRequest(previous)
    assert result == {"items": ["ok"]}
    assert request.response.getStatus() == 200
    assert request.response.getHeader(HEADER) == "not_built"


def test_rest_search_without_text_is_untouched(site: Site) -> None:
    site.marker("not_built")
    browser = site.rest("@search?portal_type=Document")
    assert browser.headers["status"].startswith("200")
    assert site.ids(body(browser)["items"]) == sorted(f"pub{n}" for n in range(5))
    assert HEADER not in browser.headers


def test_rest_services_are_layer_bound(integration: Any) -> None:
    portal = integration["portal"]
    request = integration["request"]
    request.environ["HTTP_ACCEPT"] = "application/json"
    noLongerProvides(request, ICollectiveLancedbLayer)
    found = queryMultiAdapter((portal, request), name="GET_application_json_@search")
    assert found is not None
    assert not isinstance(found, status.SearchGet)
