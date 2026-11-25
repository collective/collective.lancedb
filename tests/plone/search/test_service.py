"""The search service: one restricted catalog search, then snippets for the
page from the backend."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from Products.CMFPlone.CatalogTool import CatalogTool

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.catalog.uninstall import restore_plain_index
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.search.service import DISPLAY_UNAVAILABLE
from collective.lancedb.search.service import MAX_OFFSET
from collective.lancedb.search.service import MAX_PAGE_SIZE
from collective.lancedb.search.service import MAX_TEXT_LENGTH
from collective.lancedb.search.service import InvalidRequest
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.search.service import SearchService
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.text.fulltext import INCOMPLETE
from collective.lancedb.vector.service import site_search_counts

from ..entries.conftest import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def anonymous(site: Site) -> Iterator[Site]:
    logout()
    yield site
    setRoles(site.portal, TEST_USER_ID, ["Manager"])
    login(site.portal, TEST_USER_NAME)


def search(site: Site, text: str = "kumquat", **kw: Any) -> Any:
    return SearchService(site.portal).search(SearchRequest(text=text, **kw))


@pytest.fixture
def catalog_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    original = CatalogTool.searchResults

    def spy(self: Any, query: Any = None, **kw: Any) -> Any:
        calls.append(dict(kw))
        return original(self, query, **kw)

    monkeypatch.setattr(CatalogTool, "searchResults", spy)
    return calls


def fetch_calls(site: Site, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    original = site.backend.fetch_texts

    def spy(table: Any, predicate: Any, **kw: Any) -> Any:
        calls.append(predicate)
        return original(table, predicate, **kw)

    monkeypatch.setattr(site.backend, "fetch_texts", spy)
    return calls


def test_keyword_calls_the_restricted_catalog_once(
    anonymous: Site, catalog_calls: list[dict[str, Any]]
) -> None:
    anonymous.match("pub2")
    search(anonymous, filters={"portal_type": "Document"})
    (call,) = catalog_calls
    assert call == {"SearchableText": "kumquat", "portal_type": "Document"}
    assert "sort_on" not in call and "show_inactive" not in call


def test_same_hits_and_order_as_the_catalog(anonymous: Site) -> None:
    anonymous.match("pub3", "pub1", "pub4")
    found = search(anonymous)
    catalog = anonymous.portal.portal_catalog(SearchableText="kumquat")
    assert [item.hit.uid for item in found.items] == [b.UID for b in catalog]
    assert [item.hit.uid for item in found.items] == [
        anonymous.uids[name] for name in ("pub3", "pub1", "pub4")
    ]


def test_display_is_read_only_for_the_page(
    anonymous: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fetch_calls(anonymous, monkeypatch)
    anonymous.match("pub0", "pub1", "pub2", "pub3")
    found = search(anonymous, offset=1, limit=2)
    (predicate,) = calls
    assert predicate.uids == tuple(item.hit.uid for item in found.items)
    assert len(predicate.uids) == 2
    assert predicate.acl == Tokens(("Anonymous",))
    assert predicate.acl is not UNRESTRICTED
    assert all(item.snippet is not None for item in found.items)


def test_no_snippet_no_display_read(
    anonymous: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fetch_calls(anonymous, monkeypatch)
    anonymous.match("pub2")
    found = search(anonymous, include_snippet=False)
    assert calls == []
    assert [item.snippet for item in found.items] == [None]


@pytest.mark.parametrize(
    "state", ["not_built", "failed", "backend_error", "incomplete", "role_none"]
)
def test_unavailable_reasons(anonymous: Site, state: str) -> None:
    anonymous.match("pub2")
    expected = {
        "not_built": "not_built",
        "failed": "build_failed",
        "backend_error": "lance_error",
        "incomplete": "incomplete",
        "role_none": "role_none",
    }[state]
    if state in ("not_built", "failed"):
        anonymous.marker(state)
    elif state == "backend_error":
        anonymous.match("pub2", error=BackendReadError("x"))
    elif state == "incomplete":
        anonymous.match("pub2", reason=INCOMPLETE)
    with pytest.raises(SearchUnavailable) as raised:
        if state == "role_none":
            from pathlib import Path
            from tempfile import gettempdir

            with use_settings(
                Settings(role=Role.NONE, uri=None, client_home=Path(gettempdir()))
            ):
                search(anonymous)
        else:
            search(anonymous)
    assert raised.value.reason == expected


@pytest.mark.parametrize(
    ("text", "reason"), [("NOT a", "parse_error"), ("a ? b", "unsupported_syntax")]
)
def test_bad_expression_stops_before_the_catalog(
    anonymous: Site, catalog_calls: list[dict[str, Any]], text: str, reason: str
) -> None:
    with pytest.raises(SearchUnavailable) as raised:
        search(anonymous, text)
    assert raised.value.reason == reason
    assert catalog_calls == []


def test_stale_index_still_answers(anonymous: Site) -> None:
    anonymous.match("pub2")
    anonymous.freshness.state = "stale"
    assert [item.hit.uid for item in search(anonymous).items] == [
        anonymous.uids["pub2"]
    ]


def test_index_not_replaced_is_refused(
    site: Site, catalog_calls: list[dict[str, Any]]
) -> None:
    from Products.CMFCore.indexing import processQueue

    restore_plain_index(site.portal)
    site.portal.portal_catalog.manage_reindexIndex(ids=["SearchableText"])
    processQueue()
    assert len(
        site.portal.portal_catalog.unrestrictedSearchResults(SearchableText="kumquat")
    )
    catalog_calls.clear()
    with pytest.raises(SearchUnavailable) as raised:
        search(site)
    assert raised.value.reason == "index_not_replaced"
    assert catalog_calls == []


@pytest.mark.usefixtures("site_search_counts")
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_vector_modes_without_the_extra_are_not_installed(
    anonymous: Site, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import vectorize

    monkeypatch.setattr(vectorize, "fastembed_available", lambda: False)
    with pytest.raises(SearchUnavailable) as raised:
        search(anonymous, mode=mode)
    assert raised.value.reason == "vector_not_installed"
    # The REST service refuses: no ranking of the search page is counted.
    assert site_search_counts() == (0, {})


@pytest.mark.usefixtures("site_search_counts")
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_vector_modes_turned_off_are_disabled(
    anonymous: Site, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import vectorize

    # With the extra (whether this environment has it or not), the setting
    # is what refuses: off by default. Keyword search is not asked instead.
    monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
    anonymous.match("pub2")
    with pytest.raises(SearchUnavailable) as raised:
        search(anonymous, mode=mode)
    assert raised.value.reason == "vector_disabled"
    # The REST service refuses: no ranking of the search page is counted.
    assert site_search_counts() == (0, {})


ARGUMENTS: list[tuple[dict[str, Any], bool]] = [
    ({"text": ""}, False),
    ({"text": "   "}, False),
    ({"text": "x" * (MAX_TEXT_LENGTH + 1)}, False),
    ({"text": "kumquat", "mode": "fuzzy"}, False),
    ({"text": "kumquat", "offset": -1}, False),
    ({"text": "kumquat", "offset": MAX_OFFSET + 1}, False),
    ({"text": "kumquat", "offset": True}, False),
    ({"text": "kumquat", "limit": 0}, False),
    ({"text": "kumquat", "limit": MAX_PAGE_SIZE + 1}, False),
    ({"text": "kumquat", "filters": {"sort_on": "id"}}, False),
    ({"text": "kumquat", "filters": {"portal_type": {"not": "Folder"}}}, False),
    ({"text": "&"}, False),
    ({"text": "kumquat", "offset": MAX_OFFSET, "limit": MAX_PAGE_SIZE}, True),
    ({"text": "kumquat", "filters": {"path": {"query": "/plone", "depth": 1}}}, True),
]


@pytest.mark.parametrize(("arguments", "accepted"), ARGUMENTS, ids=repr)
def test_argument_table(
    anonymous: Site, arguments: dict[str, Any], accepted: bool
) -> None:
    anonymous.match("pub2")
    text = arguments.pop("text")
    if accepted:
        search(anonymous, text, **arguments)
    else:
        with pytest.raises(InvalidRequest):
            search(anonymous, text, **arguments)


def test_display_failure_keeps_the_page(anonymous: Site) -> None:
    anonymous.match("pub2")
    original = anonymous.backend.fetch_texts

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise BackendReadError("x")

    anonymous.backend.fetch_texts = broken  # type: ignore[method-assign]
    try:
        found = search(anonymous)
    finally:
        anonymous.backend.fetch_texts = original  # type: ignore[method-assign]
    assert [(i.snippet, i.snippet_unavailable) for i in found.items] == [
        (None, DISPLAY_UNAVAILABLE)
    ]


def test_null_description_becomes_empty_string(anonymous: Site) -> None:
    anonymous.match("pub2")
    found = search(anonymous)
    (item,) = found.items
    assert item.snippet is not None
    assert item.snippet.matched


def test_total_and_has_more(anonymous: Site) -> None:
    anonymous.match("pub0", "pub1", "pub2", "private")
    found = search(anonymous, limit=2)
    assert found.total == 3  # the private document is not counted
    assert found.has_more
    assert len(found.items) == 2
    rest = search(anonymous, offset=2, limit=2)
    assert not rest.has_more and len(rest.items) == 1


def test_no_pre_authorization_counts_in_response_or_log(
    anonymous: Site, caplog: pytest.LogCaptureFixture
) -> None:
    anonymous.match("pub2", "private")
    with caplog.at_level(logging.DEBUG):
        found = search(anonymous)
    assert found.total == 1
    assert anonymous.uids["private"] not in caplog.text
    assert [item.hit.uid for item in found.items] == [anonymous.uids["pub2"]]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"limit": 0}, "limit must be an integer from 1 to 100"),
        ({"offset": -1}, "offset must be an integer from 0 to 1000"),
    ],
)
def test_a_caller_without_names_is_told_the_service_names(
    anonymous: Site, arguments: dict[str, Any], message: str
) -> None:
    anonymous.match("pub2")
    with pytest.raises(InvalidRequest) as caught:
        search(anonymous, "kumquat", **arguments)
    assert str(caught.value) == message
