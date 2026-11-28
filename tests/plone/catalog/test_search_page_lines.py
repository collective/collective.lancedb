"""The search page's count line: a sentence of its own when the page asks
for the hybrid ranking, and, with the setting on, a request for words
instead of a search when neither words nor a filter were given."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
import transaction
from zope.component import getGlobalSiteManager
from zope.component import queryUtility
from zope.i18n.interfaces import ITranslationDomain
from zope.i18n.translationdomain import TranslationDomain
from zope.interface import alsoProvides

from collective.lancedb.browser import search as search_module
from collective.lancedb.interfaces import ICollectiveLancedbLayer

from .conftest import Lance

#: "Enter the words to search for." in Japanese.
ENTER_JA = (
    "\u691c\u7d22\u8a9e\u3092\u5165\u529b\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
)

pytestmark = pytest.mark.plone

PREFIX = "collective.lancedb"
HYBRID_EN = "items, including pages close in meaning"
#: The longer sentence of earlier versions, which wrapped on a phone.
OLD_HYBRID_EN = "close to them in meaning"
#: The Japanese sentence after the number, as this package ships it.
HYBRID_JA = (
    " \u4ef6\uff08\u5185\u5bb9\u306e\u8fd1\u3044\u30da\u30fc\u30b8\u3092"
    "\u542b\u307f\u307e\u3059\uff09"
)
#: Words of the longer Japanese sentence of earlier versions.
OLD_HYBRID_JA = "\u691c\u7d22\u8a9e\u3092\u542b\u307e\u306a\u3044"
ENTER_EN = "Enter the words to search for."
PLONE_LINE = "items matching your search terms."
NO_RESULTS = '<div class="alert alert-info">No results were found.</div>'
HIDDEN_NUMBER = '<span id="search-results-number" hidden></span>'


# -- helpers --------------------------------------------------------------------


def view(lance: Lance, name: str = "search", context: Any = None, **form: Any) -> Any:
    request = lance.portal.REQUEST
    alsoProvides(request, ICollectiveLancedbLayer)
    request.form.clear()
    request.form.update(form)
    return (context or lance.portal).restrictedTraverse(f"@@{name}")


def count_line(html: str) -> str:
    match = re.search(
        r'<span[^>]*\bid="results-count"[^>]*>(.*?)</span>\s*</a>', html, re.S
    )
    assert match, "no count line"
    return " ".join(match.group(1).split())


def results_box(html: str) -> str:
    match = re.search(
        r'(<div id="search-results"[^>]*>)(.*?)(</div>\s*</div>)', html, re.S
    )
    assert match, "no results box"
    return match.group(2)


def hybrid_setting(lance: Lance) -> None:
    lance.portal.portal_registry[f"{PREFIX}.site_search_mode"] = "hybrid"


def require_text(lance: Lance, on: bool = True) -> None:
    lance.portal.portal_registry[f"{PREFIX}.site_search_require_text"] = on


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Any:
    """This process answers vector and hybrid searches (no reason)."""
    from collective.lancedb.vector import service

    monkeypatch.setattr(service, "search_unavailable_reason", lambda site, **kw: None)
    return service


@pytest.fixture
def catalog_calls(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """The queries the page asked the catalog (the search itself)."""
    from Acquisition import aq_base

    calls: list[dict[str, Any]] = []
    tool = type(aq_base(lance.catalog))
    original = tool.__call__

    def spy(self: Any, *args: Any, **query: Any) -> Any:
        calls.append(dict(query))
        return original(self, *args, **query)

    monkeypatch.setattr(tool, "__call__", spy)
    return calls


class _Messages:
    """A message catalog of one language, as zope.i18n reads one."""

    def __init__(self, language: str, messages: dict[str, str]) -> None:
        self.language = language
        self._messages = messages

    def getIdentifier(self) -> str:
        return f"test-{self.language}"

    def queryMessage(self, msgid: str, default: str | None = None) -> str | None:
        return self._messages.get(msgid, default)

    def getMessage(self, msgid: str) -> str:
        return self._messages[msgid]


@pytest.fixture
def domain() -> Iterator[TranslationDomain]:
    """The add-on's translation domain, with catalogs the test adds."""
    gsm = getGlobalSiteManager()
    before = queryUtility(ITranslationDomain, name="collective.lancedb")
    made = TranslationDomain("collective.lancedb")
    gsm.registerUtility(made, ITranslationDomain, name="collective.lancedb")
    yield made
    gsm.unregisterUtility(made, ITranslationDomain, name="collective.lancedb")
    if before is not None:
        gsm.registerUtility(before, ITranslationDomain, name="collective.lancedb")


def language(lance: Lance, code: str) -> None:
    request = lance.portal.REQUEST
    # Plone's language binding (the site's default language) comes first;
    # without it, the browser's language decides.
    request["LANGUAGE_TOOL"] = None
    request["LANGUAGE"] = code
    request["HTTP_ACCEPT_LANGUAGE"] = code


# -- the hybrid sentence ----------------------------------------------------------


def test_hybrid_sentence_replaces_the_count_line(lance: Lance, answers: Any) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    html = view(lance, SearchableText="kumquat")()
    line = count_line(html)
    assert HYBRID_EN in line
    assert OLD_HYBRID_EN not in html
    # One result is counted in the same sentence, as before.
    assert line.endswith(">1</span> " + HYBRID_EN)
    assert html.count('id="results-count"') == 1


@pytest.mark.parametrize(
    "form",
    [
        {"SearchableText": "kumquat", "sort_on": "Date"},
        {"SearchableText": "kumquat", "UID": "abc"},
    ],
)
def test_no_mark_keeps_plones_line(
    lance: Lance, answers: Any, form: dict[str, Any]
) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    assert PLONE_LINE in count_line(view(lance, **form)())


def test_keyword_setting_keeps_plones_line(lance: Lance, answers: Any) -> None:
    lance.match(lance.doc("kumquat"))
    assert PLONE_LINE in count_line(view(lance, SearchableText="kumquat")())


def test_a_process_that_cannot_answer_keeps_plones_line(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import service

    monkeypatch.setattr(
        service, "search_unavailable_reason", lambda site, **kw: "vector_disabled"
    )
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    assert PLONE_LINE in count_line(view(lance, SearchableText="kumquat")())


def test_no_result_keeps_plones_line(lance: Lance, answers: Any) -> None:
    hybrid_setting(lance)
    lance.doc("kumquat")
    lance.match()
    line = count_line(view(lance, SearchableText="nothing")())
    assert PLONE_LINE in line and ">0</span>" in line


def test_hybrid_sentence_in_the_ajax_rendering(lance: Lance, answers: Any) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    assert HYBRID_EN in count_line(
        view(lance, SearchableText="kumquat", ajax_load="1")()
    )


def test_hybrid_sentence_is_translated(lance: Lance, answers: Any, domain: Any) -> None:
    domain.addCatalog(
        _Messages(
            "ja",
            {
                "search_results_count_hybrid": (
                    "${number} \u4ef6\uff08\u8fd1\u3044\u5185\u5bb9\uff09"
                )
            },
        )
    )
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    language(lance, "ja")
    line = count_line(view(lance, SearchableText="kumquat")())
    assert line.endswith("\u4ef6\uff08\u8fd1\u3044\u5185\u5bb9\uff09")
    language(lance, "de")
    assert HYBRID_EN in count_line(view(lance, SearchableText="kumquat")())


def shipped_japanese() -> dict[str, str]:
    """The Japanese messages this package ships, read from its ``.po``
    (the ``.mo`` is made from it when the package is built)."""
    from pathlib import Path

    import collective.lancedb

    po = Path(collective.lancedb.__file__).parent / "locales/ja/LC_MESSAGES"
    text = (po / "collective.lancedb.po").read_text(encoding="utf-8")
    return dict(re.findall(r'msgid "([^"]+)"\nmsgstr "([^"]*)"', text))


def test_hybrid_sentence_in_the_shipped_japanese(
    lance: Lance, answers: Any, domain: Any
) -> None:
    domain.addCatalog(_Messages("ja", shipped_japanese()))
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    language(lance, "ja")
    html = view(lance, SearchableText="kumquat")()
    line = count_line(html)
    assert line.endswith(">1</span>" + HYBRID_JA)
    assert OLD_HYBRID_JA not in html
    assert HYBRID_EN not in html


def test_translation_is_escaped_and_numbered(
    lance: Lance, answers: Any, domain: Any
) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    language(lance, "ja")
    domain.addCatalog(
        _Messages("ja", {"search_results_count_hybrid": "<b>${number}</b> \\1 \\g<0>"})
    )
    line = count_line(view(lance, SearchableText="kumquat")())
    assert "&lt;b&gt;" in line and "<b>" not in line
    assert "\\1 \\g&lt;0&gt;" in line or "\\1 \\g<0>" not in line


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("no number here", True),
        ("${number} once", True),
        ("${number} and ${number}", False),
    ],
)
def test_number_placeholders(
    lance: Lance, answers: Any, domain: Any, text: str, kept: bool
) -> None:
    domain.addCatalog(_Messages("ja", {"search_results_count_hybrid": text}))
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    language(lance, "ja")
    line = count_line(view(lance, SearchableText="kumquat")())
    if kept:
        assert line.count('id="search-results-number"') == 1
        assert text.replace("${number}", "").strip() in line
    else:
        # The number named twice: Plone's (translated) line is kept.
        assert "and" not in line and line.count('id="search-results-number"') == 1


def test_a_search_term_that_looks_like_the_id_changes_nothing_else(
    lance: Lance, answers: Any
) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    html = view(lance, SearchableText='kumquat id="results-count"')()
    assert HYBRID_EN in count_line(html)


def test_the_mark_does_not_outlive_a_rendering(lance: Lance, answers: Any) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    page = view(lance, SearchableText="kumquat")
    assert HYBRID_EN in count_line(page())
    page.request.form["sort_on"] = "Date"
    assert PLONE_LINE in count_line(page())


def test_live_search_is_not_changed(lance: Lance, answers: Any) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    html = view(lance, "ajax-search", SearchableText="kumquat")()
    assert HYBRID_EN not in html and ENTER_EN not in html


# -- the shapes the page changes ----------------------------------------------------


@pytest.mark.parametrize(
    "template",
    [
        # Two count lines.
        '<span id="results-count"><span id="search-results-number">1</span> a</span>'
        '<span id="results-count"><span id="search-results-number">1</span> b</span>',
        # Only a data-id.
        '<span data-id="results-count">'
        '<span id="search-results-number">1</span> a</span>',
        # An element inside the line.
        '<span id="results-count"><span id="search-results-number">1</span>'
        " <b>a</b></span>",
        # The id in another attribute's value.
        "<span title='id=\"results-count\"'>"
        '<span id="search-results-number">1</span> a</span>',
        # Nothing of the kind.
        "<p>nothing</p>",
        # A ">" inside an attribute of the line or of the number.
        '<span id="results-count" title="a > b">'
        '<span id="search-results-number">1</span>'
        " items matching your search terms.</span>",
        '<span id="results-count">'
        '<span id="search-results-number" title="a > b">1</span>'
        " items matching your search terms.</span>",
        # Self-closing tags.
        '<span id="results-count"/><span id="search-results-number">1</span>'
        " items matching your search terms.</span>",
        '<span id="results-count"><span id="search-results-number"/>1</span>'
        " items matching your search terms.</span>",
        # An attribute given twice.
        '<span id="results-count" class="a" class="b">'
        '<span id="search-results-number">1</span>'
        " items matching your search terms.</span>",
        '<span id="results-count">'
        '<span id="search-results-number" class="a" class="b">1</span>'
        " items matching your search terms.</span>",
    ],
)
def test_unknown_shapes_are_left_as_they_are(
    lance: Lance, answers: Any, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    page = view(lance, SearchableText="kumquat")
    monkeypatch.setattr(type(page), "index", lambda self: (self.results(), template)[1])
    assert page() == template


def test_the_real_id_is_changed_next_to_a_data_id(
    lance: Lance, answers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    template = (
        '<i data-id="results-count">x</i>'
        '<span class="d-flex" id="results-count">'
        '<span id="search-results-number">1</span>'
        " items matching your search terms.</span>"
    )
    page = view(lance, SearchableText="kumquat")
    monkeypatch.setattr(type(page), "index", lambda self: (self.results(), template)[1])
    html = page()
    assert html.startswith('<i data-id="results-count">x</i>')
    assert HYBRID_EN in html


def test_a_rendering_that_is_not_text_is_returned_as_it_is(
    lance: Lance, answers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hybrid_setting(lance)
    page = view(lance, SearchableText="kumquat")
    marker = object()
    monkeypatch.setattr(type(page), "index", lambda self: (self.results(), marker)[1])
    assert page() is marker


def test_a_failure_after_rendering_returns_the_page_as_rendered(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import service

    def broken(site: Any, **kw: Any) -> None:
        raise RuntimeError("broken")

    monkeypatch.setattr(service, "search_unavailable_reason", broken)
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    assert PLONE_LINE in count_line(view(lance, SearchableText="kumquat")())


def test_a_conflict_after_rendering_is_raised(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ZODB.POSException import ConflictError

    from collective.lancedb.vector import service

    def conflict(site: Any, **kw: Any) -> None:
        raise ConflictError()

    monkeypatch.setattr(service, "search_unavailable_reason", conflict)
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    with pytest.raises(ConflictError):
        view(lance, SearchableText="kumquat")()
    transaction.abort()


# -- no words: the setting ------------------------------------------------------------


DEFAULT_FORM = {
    "SearchableText": "",
    "sort_on": "",
    "sort_order": "",
    "b_start": 0,
    "advanced_search": "False",
    "pt_toggle": "#",
}


def default_form(lance: Lance, page_types: list[str]) -> dict[str, Any]:
    from DateTime import DateTime
    from ZPublisher.HTTPRequest import record

    created = record()
    created.query = DateTime("1970-01-02")
    created.range = "min"
    return {**DEFAULT_FORM, "created": created, "portal_type": list(page_types)}


def types_of(lance: Lance) -> list[str]:
    return list(view(lance).types_list())


def test_the_setting_is_off_by_default(lance: Lance, catalog_calls: list[Any]) -> None:
    assert lance.portal.portal_registry[f"{PREFIX}.site_search_require_text"] is False
    lance.doc("kumquat")
    html = view(lance, **default_form(lance, types_of(lance)))()
    assert catalog_calls, "Plone searches as before"
    assert ENTER_EN not in html


def test_no_words_no_filter_asks_for_words(
    lance: Lance, catalog_calls: list[Any]
) -> None:
    lance.doc("kumquat")
    require_text(lance)
    form = default_form(lance, types_of(lance))
    catalog_calls.clear()
    html = view(lance, **form)()
    assert catalog_calls == []
    line = count_line(html)
    assert ENTER_EN in line and HIDDEN_NUMBER in line
    assert 'search-results-number" class' not in line
    assert results_box(html).strip() == ""


@pytest.mark.parametrize("text", [" ", "\u3000", "\n\t"])
def test_only_spaces_and_no_filter_asks_for_words(
    lance: Lance, catalog_calls: list[Any], text: str
) -> None:
    require_text(lance)
    catalog_calls.clear()
    html = view(lance, SearchableText=text)()
    assert catalog_calls == []
    assert ENTER_EN in count_line(html)


#: Words Plone's search page turns into no text at all: its marks of
#: syntax become spaces and empty quotes are dropped.
MUNGED_TO_NOTHING = ["-", "?", "+", "*", "? * +", '""', '" "', "-\u3000*"]


@pytest.mark.parametrize("text", MUNGED_TO_NOTHING)
def test_words_plone_makes_nothing_of_ask_for_words(
    lance: Lance, catalog_calls: list[Any], text: str
) -> None:
    lance.doc("kumquat")
    require_text(lance)
    catalog_calls.clear()
    html = view(lance, SearchableText=text)()
    assert catalog_calls == []
    line = count_line(html)
    assert ENTER_EN in line and HIDDEN_NUMBER in line
    assert results_box(html).strip() == ""


@pytest.mark.parametrize("text", ["kumquat-", "-kumquat", "kumquat*", '"kumquat"'])
def test_words_with_marks_are_searched(
    lance: Lance, catalog_calls: list[Any], text: str
) -> None:
    require_text(lance)
    lance.match(lance.doc("kumquat"))
    catalog_calls.clear()
    html = view(lance, SearchableText=text)()
    assert catalog_calls
    assert ENTER_EN not in html
    assert PLONE_LINE in count_line(html)


@pytest.mark.parametrize("text", MUNGED_TO_NOTHING)
def test_words_plone_makes_nothing_of_are_searched_when_off(
    lance: Lance, catalog_calls: list[Any], text: str
) -> None:
    lance.doc("kumquat")
    require_text(lance, False)
    catalog_calls.clear()
    html = view(lance, SearchableText=text)()
    assert catalog_calls, "Plone searches as before"
    assert ENTER_EN not in html


@pytest.mark.parametrize("form", [{}, {"sort_on": "Date"}])
def test_nothing_or_sort_only_asks_for_words(
    lance: Lance, catalog_calls: list[Any], form: dict[str, Any]
) -> None:
    lance.portal.portal_registry["plone.sort_on"] = "Date"
    require_text(lance)
    catalog_calls.clear()
    html = view(lance, **form)()
    assert catalog_calls == []
    assert ENTER_EN in count_line(html)


def test_words_are_searched_as_before(lance: Lance, catalog_calls: list[Any]) -> None:
    require_text(lance)
    lance.match(lance.doc("kumquat"))
    html = view(lance, SearchableText="kumquat")()
    assert catalog_calls
    assert PLONE_LINE in count_line(html)


@pytest.mark.parametrize(
    "extra",
    [
        {"Subject": ["harbour"]},
        {"path": "/plone/folder"},
        {"portal_type": ["Document"]},
    ],
)
def test_a_filter_without_words_is_searched(
    lance: Lance, catalog_calls: list[Any], extra: dict[str, Any]
) -> None:
    from plone import api

    # Two types in use, so that one of them is a choice of the visitor.
    lance.doc("kumquat")
    api.content.create(lance.portal, "Folder", id="folder", title="folder")
    require_text(lance)
    form = {**default_form(lance, types_of(lance)), **extra}
    catalog_calls.clear()
    html = view(lance, **form)()
    assert catalog_calls
    assert ENTER_EN not in html


def test_a_tag_link_lists_the_tag(lance: Lance, catalog_calls: list[Any]) -> None:
    require_text(lance)
    lance.doc("tagged", subject=["harbour"])
    lance.doc("other")
    catalog_calls.clear()
    html = view(lance, Subject=["harbour"])()
    assert catalog_calls
    assert ">1</span>" in count_line(html)


def test_a_date_after_ever_is_searched(lance: Lance, catalog_calls: list[Any]) -> None:
    from DateTime import DateTime
    from ZPublisher.HTTPRequest import record

    require_text(lance)
    created = record()
    created.query = DateTime() - 7
    created.range = "min"
    form = {**default_form(lance, types_of(lance)), "created": created}
    catalog_calls.clear()
    view(lance, **form)()
    assert catalog_calls


@pytest.mark.parametrize("text", [" ", "\u3000", "-", '""'])
@pytest.mark.parametrize("extra", [{"Subject": ["harbour"]}, {"path": "/plone"}])
def test_only_spaces_with_a_filter_goes_to_plone_unchanged(
    lance: Lance, catalog_calls: list[Any], text: str, extra: dict[str, Any]
) -> None:
    queries = []
    for on in (False, True):
        require_text(lance, on)
        catalog_calls.clear()
        html = view(lance, SearchableText=text, **extra)()
        assert ENTER_EN not in html and NO_RESULTS in html
        queries.append(catalog_calls[:])
    assert queries[0] == queries[1]


def test_empty_words_with_a_tag_list_the_tag(
    lance: Lance, catalog_calls: list[Any]
) -> None:
    require_text(lance)
    lance.doc("tagged", subject=["harbour"])
    html = view(lance, SearchableText="", Subject=["harbour"])()
    assert ">1</span>" in count_line(html)


def test_words_not_a_string_are_left_to_plone(lance: Lance) -> None:
    # Not read as empty: what Plone makes of it is Plone's (Plone 6.0
    # cannot render the page with a list of words at all).
    require_text(lance)
    page = view(lance, SearchableText=[])
    assert page._asks_for_words({}) is False
    assert page._asks_for_words({"SearchableText": []}) is False
    assert page._asks_for_words({"SearchableText": ""}) is True
    # The query's words are read as Plone reads them too.
    assert page._asks_for_words({"SearchableText": "? -"}) is True
    assert page._asks_for_words({"SearchableText": "a-"}) is False


def test_words_in_the_form_when_the_query_has_none(lance: Lance) -> None:
    require_text(lance)
    page = view(lance, SearchableText="kumquat")
    page._rendering = True
    try:
        assert page.filter_query({"SearchableText": None}) is not None
    finally:
        page._rendering = False


def test_no_words_in_the_ajax_rendering(lance: Lance) -> None:
    require_text(lance)
    form = {**default_form(lance, types_of(lance)), "ajax_load": "1"}
    html = view(lance, **form)()
    assert ENTER_EN in count_line(html)
    assert results_box(html).strip() == ""


def test_ajax_round_trip_brings_plones_line_back(lance: Lance) -> None:
    require_text(lance)
    lance.match(lance.doc("kumquat"))
    empty = view(lance, **{**default_form(lance, types_of(lance)), "ajax_load": "1"})()
    assert HIDDEN_NUMBER in count_line(empty)
    full = view(lance, SearchableText="kumquat", ajax_load="1")()
    line = count_line(full)
    assert PLONE_LINE in line and ">1</span>" in line
    assert "search-results" in full and "No results" not in results_box(full)


def test_no_words_in_a_language_without_a_translation(
    lance: Lance, domain: Any
) -> None:
    require_text(lance)
    language(lance, "de")
    html = view(lance)()
    line = count_line(html)
    assert ENTER_EN in line and HIDDEN_NUMBER in line
    assert results_box(html).strip() == ""


def test_no_words_translated(lance: Lance, domain: Any) -> None:
    domain.addCatalog(
        _Messages(
            "ja",
            {"search_enter_words": ENTER_JA},
        )
    )
    require_text(lance)
    language(lance, "ja")
    assert ENTER_JA in count_line(view(lance)())


def test_direct_results_are_not_stopped(lance: Lance, catalog_calls: list[Any]) -> None:
    require_text(lance)
    lance.doc("kumquat")
    page = view(lance)
    catalog_calls.clear()
    page.results(query={"portal_type": ["Document"]})
    assert catalog_calls
    # After a rendering of the same view, and after a rendering that failed.
    page()
    catalog_calls.clear()
    page.results(query={"portal_type": ["Document"]})
    assert catalog_calls


def test_direct_results_after_a_failed_rendering(
    lance: Lance, catalog_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    require_text(lance)
    page = view(lance)

    def failing(self: Any) -> str:
        self.results()
        raise RuntimeError("template")

    rendered = type(page).index
    monkeypatch.setattr(type(page), "index", failing)
    with pytest.raises(RuntimeError):
        page()
    monkeypatch.setattr(type(page), "index", rendered)
    catalog_calls.clear()
    page.results(query={"portal_type": ["Document"]})
    assert catalog_calls


def test_another_notice_in_the_results_box_stays(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_text(lance)
    notice = '<div class="alert alert-info">Search is temporarily unavailable.</div>'
    shapes = [
        notice,
        '<div class="alert alert-info" title="a > b">No results were found.</div>',
        '<div class="alert alert-info"/>No results were found.</div>',
        '<div class="alert alert-info" class="alert alert-info">'
        "No results were found.</div>",
        "<div>No results were found.</div>",
        '<div class="alert alert-info" role="status">No results were found.</div>',
        NO_RESULTS + NO_RESULTS,
        '<div class="alert alert-info"><b>No results were found.</b></div>',
    ]
    for inner in shapes:
        template = (
            '<span class="d-flex" id="results-count"><span id="search-results-number">0'
            "</span> items matching your search terms.</span>"
            f'<div id="search-results">{inner}</div>'
        )
        page = view(lance)
        monkeypatch.setattr(
            type(page), "index", lambda self, t=template: (self.results(), t)[1]
        )
        html = page()
        assert ENTER_EN in html
        assert inner in html


def test_plones_no_results_after_a_search_stays(lance: Lance) -> None:
    require_text(lance)
    lance.match()
    html = view(lance, SearchableText="nothing")()
    assert NO_RESULTS in html


def test_a_failure_while_hiding_returns_the_whole_page(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_text(lance)
    calls = []
    real = search_module.translate

    def failing_on_plone(message: Any, **kw: Any) -> Any:
        calls.append(message)
        if getattr(message, "domain", None) == "plone":
            raise RuntimeError("translation")
        return real(message, **kw)

    monkeypatch.setattr(search_module, "translate", failing_on_plone)
    html = view(lance)()
    line = count_line(html)
    assert PLONE_LINE in line and HIDDEN_NUMBER not in line
    assert NO_RESULTS in html


@pytest.mark.parametrize(
    "form",
    [
        # A created that is not a mapping is left to the unit test: Plone's
        # template itself reads it with .get() and cannot render the page.
        {"created": {"query": "2026-01-01", "range": "min"}},
        {"created": {"query": ["2026-01-01", "2026-02-01"], "range": "min:max"}},
        {"created": {"query": 5, "range": "min"}},
    ],
)
def test_created_that_plone_drops_asks_for_words(
    lance: Lance, catalog_calls: list[Any], form: dict[str, Any]
) -> None:
    require_text(lance)
    catalog_calls.clear()
    html = view(lance, **form)()
    assert catalog_calls == []
    assert ENTER_EN in count_line(html)


def test_created_a_number_after_ever_is_searched(
    lance: Lance, catalog_calls: list[Any]
) -> None:
    require_text(lance)
    catalog_calls.clear()
    view(lance, created={"query": 2000000000, "range": "min"})()
    assert catalog_calls


# -- a navigation root below the site ------------------------------------------------


@pytest.fixture
def subsite(lance: Lance) -> Any:
    from plone.base.interfaces import INavigationRoot

    from plone import api

    folder = api.content.create(lance.portal, "Folder", id="sub", title="sub")
    alsoProvides(folder, INavigationRoot)
    return folder


def test_subsite_without_a_filter_asks_for_words(
    lance: Lance, subsite: Any, catalog_calls: list[Any]
) -> None:
    require_text(lance)
    catalog_calls.clear()
    html = view(lance, context=subsite, **default_form(lance, types_of(lance)))()
    assert catalog_calls == []
    assert ENTER_EN in count_line(html)


def test_subsite_with_a_tag_keeps_plones_path(
    lance: Lance, subsite: Any, catalog_calls: list[Any]
) -> None:
    require_text(lance)
    catalog_calls.clear()
    view(lance, context=subsite, Subject=["harbour"])()
    assert catalog_calls
    assert catalog_calls[0]["path"] == "/".join(subsite.getPhysicalPath())


def test_subsite_with_a_path_keeps_that_path(
    lance: Lance, subsite: Any, catalog_calls: list[Any]
) -> None:
    require_text(lance)
    catalog_calls.clear()
    view(lance, context=subsite, path="/plone/elsewhere")()
    assert catalog_calls
    assert catalog_calls[0]["path"] == "/plone/elsewhere"


@pytest.mark.parametrize(
    "box",
    [
        '<div id="search-results" title="a > b">',
        '<div id="search-results" class="a" class="b">',
    ],
)
def test_an_odd_results_box_keeps_its_notice(
    lance: Lance, monkeypatch: pytest.MonkeyPatch, box: str
) -> None:
    require_text(lance)
    template = (
        '<span class="d-flex" id="results-count">'
        '<span id="search-results-number">0</span>'
        " items matching your search terms.</span>"
        f"{box}{NO_RESULTS}</div>"
    )
    page = view(lance)
    monkeypatch.setattr(
        type(page), "index", lambda self, t=template: (self.results(), t)[1]
    )
    html = page()
    assert ENTER_EN in html
    assert NO_RESULTS in html


def test_plones_markup_with_a_quoted_gt_elsewhere_is_changed(
    lance: Lance, answers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A ">" in an attribute of another element does not stop the change.
    hybrid_setting(lance)
    lance.match(lance.doc("kumquat"))
    template = (
        '<a title="x > y">link</a>'
        '<span class="d-flex" id="results-count">'
        '<span id="search-results-number">1</span>'
        " items matching your search terms.</span>"
    )
    page = view(lance, SearchableText="kumquat")
    monkeypatch.setattr(
        type(page), "index", lambda self, t=template: (self.results(), t)[1]
    )
    html = page()
    assert html.startswith(
        '<a title="x > y">link</a><span class="d-flex" id="results-count">'
    )
    assert HYBRID_EN in html
