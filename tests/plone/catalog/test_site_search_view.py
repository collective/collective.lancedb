"""@@search asks for the hybrid ranking when the site's setting says so;
live search and other searches do not."""

from __future__ import annotations

from typing import Any

import pytest
from zope.interface import alsoProvides

from collective.lancedb.browser import search as search_module
from collective.lancedb.browser.search import SiteSearch
from collective.lancedb.interfaces import ICollectiveLancedbLayer

from .conftest import Lance

pytestmark = pytest.mark.plone

PREFIX = "collective.lancedb"


def view(lance: Lance, name: str = "search", **form: Any) -> Any:
    request = lance.portal.REQUEST
    alsoProvides(request, ICollectiveLancedbLayer)
    request.form.clear()
    request.form.update(form)
    return lance.portal.restrictedTraverse(f"@@{name}")


def hybrid(lance: Lance) -> None:
    lance.portal.portal_registry[f"{PREFIX}.site_search_mode"] = "hybrid"


def test_search_page_is_the_add_ons_view(lance: Lance) -> None:
    assert isinstance(view(lance), SiteSearch)


def test_text_is_marked_once_munged(lance: Lance) -> None:
    # What Plone makes of the words differs between its versions: the
    # keyword query of the same view is the expected text.
    munged = view(lance, SearchableText="kumquat pie").filter_query({})
    text = munged["SearchableText"]
    assert text not in ("kumquat pie", "") and text.endswith("pie*")
    hybrid(lance)
    query = view(lance, SearchableText="kumquat pie").filter_query({})
    assert query["SearchableText"] == {"query": text, "lancedb_mode": "hybrid"}
    assert "sort_on" not in query


def test_keyword_setting_leaves_the_query(lance: Lance) -> None:
    query = view(lance, SearchableText="kumquat").filter_query({})
    assert query["SearchableText"] == "kumquat*"


@pytest.mark.parametrize(
    "form",
    [{"sort_on": "Date"}, {"UID": "abc"}, {"SearchableText": ""}],
)
def test_sorted_named_or_empty_queries_are_not_marked(
    lance: Lance, form: dict[str, Any]
) -> None:
    hybrid(lance)
    form = {"SearchableText": "kumquat", **form}
    query = view(lance, **form).filter_query({})
    assert not isinstance(query.get("SearchableText"), dict)


def test_site_default_sort_by_date_is_not_marked(lance: Lance) -> None:
    hybrid(lance)
    lance.portal.portal_registry["plone.sort_on"] = "Date"
    query = view(lance, SearchableText="kumquat").filter_query({})
    assert query["sort_on"] == "Date"
    assert query["SearchableText"] == "kumquat*"


def test_index_not_replaced_is_not_marked(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zope.interface import Interface

    class INothing(Interface):
        pass

    hybrid(lance)
    monkeypatch.setattr(search_module, "ILanceTextIndex", INothing)
    query = view(lance, SearchableText="kumquat").filter_query({})
    assert query["SearchableText"] == "kumquat*"


def test_live_search_is_not_marked(lance: Lance) -> None:
    hybrid(lance)
    query = view(lance, "ajax-search", SearchableText="kumquat").filter_query({})
    assert query["SearchableText"] == "kumquat*"


def test_search_page_renders_with_the_mark(lance: Lance) -> None:
    hybrid(lance)
    uid = lance.doc("kumquat")
    lance.match(uid)
    page = view(lance, SearchableText="kumquat")()
    assert "kumquat" in page
    # Without vector search the answer is the keyword one, without notice.
    assert lance.declared == []


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
def test_nothing_to_search_for_stays_none(lance: Lance, mode: str) -> None:
    # No text and no condition: Plone answers with no results (None).
    lance.portal.portal_registry[f"{PREFIX}.site_search_mode"] = mode
    page = view(lance)
    assert page.filter_query({}) is None
    assert "Search results" in page()
