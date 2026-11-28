"""hybrid_query(context, query), the public helper behind @@search: a new
query with the hybrid mark when every condition holds, the query given
otherwise. Each condition is taken away on its own."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from zope.interface import Interface

from collective.lancedb.browser import search as search_module
from collective.lancedb.browser.search import hybrid_query

from .conftest import Lance

pytestmark = pytest.mark.plone

PREFIX = "collective.lancedb"


def hybrid(lance: Lance) -> None:
    lance.portal.portal_registry[f"{PREFIX}.site_search_mode"] = "hybrid"


def base() -> dict[str, Any]:
    return {"SearchableText": "kumquat*", "portal_type": ["Document"]}


def test_marked_query_is_a_new_dict_and_the_given_one_is_unchanged(
    lance: Lance,
) -> None:
    hybrid(lance)
    query = base()
    before = copy.deepcopy(query)
    marked = hybrid_query(lance.portal, query)
    assert marked is not query
    assert query == before
    assert marked == {
        "SearchableText": {"query": "kumquat*", "lancedb_mode": "hybrid"},
        "portal_type": ["Document"],
    }


def test_keyword_setting_returns_the_same_query(lance: Lance) -> None:
    query = base()
    assert hybrid_query(lance.portal, query) is query
    assert query == base()


@pytest.mark.parametrize("text", ["", "   ", None, {"query": "kumquat"}])
def test_no_text_returns_the_same_query(lance: Lance, text: Any) -> None:
    hybrid(lance)
    query = {**base(), "SearchableText": text}
    assert hybrid_query(lance.portal, query) is query


def test_no_searchable_text_returns_the_same_query(lance: Lance) -> None:
    hybrid(lance)
    query = {"portal_type": ["Document"]}
    assert hybrid_query(lance.portal, query) is query


def test_sort_on_returns_the_same_query(lance: Lance) -> None:
    hybrid(lance)
    query = {**base(), "sort_on": "Date"}
    assert hybrid_query(lance.portal, query) is query


def test_uid_returns_the_same_query(lance: Lance) -> None:
    hybrid(lance)
    query = {**base(), "UID": ["abc"]}
    assert hybrid_query(lance.portal, query) is query


def test_index_not_the_add_ons_returns_the_same_query(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    class INothing(Interface):
        pass

    hybrid(lance)
    monkeypatch.setattr(search_module, "ILanceTextIndex", INothing)
    query = base()
    assert hybrid_query(lance.portal, query) is query
