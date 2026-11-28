"""has_visitor_filter: whether the search page's form narrows the search by
a choice of the visitor, as opposed to the form's own defaults and to what
Plone adds or drops by itself."""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pytest
from ZPublisher.HTTPRequest import HTTPRequest
from ZPublisher.HTTPRequest import record
from ZPublisher.HTTPResponse import HTTPResponse

from collective.lancedb.browser.search import has_visitor_filter

INDEXES = (
    "SearchableText",
    "Subject",
    "path",
    "portal_type",
    "created",
    "effective",
    "review_state",
    "Creator",
)
TYPES = ("Document", "News Item", "Folder")

#: What the search page's form sends when the visitor chose nothing.
DEFAULT_FORM = (
    "SearchableText=&sort_on=&sort_order=&b_start:int=0&advanced_search=False"
    "&created.range:record=min&created.query:record:date=1970-01-02"
    "&pt_toggle=%23"
    "&portal_type:list=Document&portal_type:list=News+Item&portal_type:list=Folder"
)


def form_of(query_string: str) -> dict[str, Any]:
    """The form as ZPublisher makes it from a query string (records,
    DateTime values, lists)."""
    environ = {
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "REQUEST_METHOD": "GET",
        "QUERY_STRING": query_string,
    }
    request = HTTPRequest(BytesIO(b""), environ, HTTPResponse())
    request.processInputs()
    return dict(request.form)


def narrows(form: dict[str, Any], **kw: Any) -> bool:
    return has_visitor_filter(form, INDEXES, TYPES, **kw)


def test_the_forms_defaults_are_not_a_filter() -> None:
    assert not narrows(form_of(DEFAULT_FORM))


def test_an_empty_form_is_not_a_filter() -> None:
    assert not narrows({})


@pytest.mark.parametrize(
    "extra",
    [
        "&Subject:list=harbour",
        "&path=/plone/folder",
        "&review_state=published",
        "&Creator=someone",
    ],
)
def test_an_index_with_a_value_is_a_filter(extra: str) -> None:
    assert narrows(form_of(DEFAULT_FORM + extra))


@pytest.mark.parametrize(
    "name",
    [
        "sort_on",
        "sort_order",
        "b_start",
        "b_size",
        "advanced_search",
        "pt_toggle",
        "ajax_load",
        "_authenticator",
        "facet.field",
        "facet",
    ],
)
def test_names_that_are_not_indexes_do_not_count(name: str) -> None:
    assert not narrows({name: "Date"})


def test_searchable_text_is_not_a_filter() -> None:
    assert not narrows({"SearchableText": "harbour"})


@pytest.mark.parametrize("value", [None, "", "   ", "\u3000", [], ["", " "], 0])
def test_empty_values_do_not_count(value: Any) -> None:
    assert not narrows({"Subject": value})


def test_a_record_counts_by_its_query() -> None:
    narrowing = record()
    narrowing.query = ["harbour"]
    narrowing.operator = "and"
    assert narrows({"Subject": narrowing})
    empty = record()
    empty.query = []
    assert not narrows({"Subject": empty})


# -- portal_type ---------------------------------------------------------------


def test_all_types_is_the_default() -> None:
    assert not narrows({"portal_type": list(TYPES)})
    assert not narrows({"portal_type": [*TYPES, "Event"]})


@pytest.mark.parametrize("value", ["Document", ["Document"], ["Document", "Folder"]])
def test_some_types_are_a_filter(value: Any) -> None:
    assert narrows({"portal_type": value})


def test_one_type_named_is_not_split_into_characters() -> None:
    # "Folder" as a string is one type, not the set of its letters.
    assert narrows({"portal_type": "Folder"})


def test_a_types_record_counts_by_its_query() -> None:
    every = record()
    every.query = list(TYPES)
    assert not narrows({"portal_type": every})
    some = record()
    some.query = ["Document"]
    assert narrows({"portal_type": some})


def test_a_types_record_with_an_operator_counts() -> None:
    # A form that is not the page's plain choice is not read as its default.
    every = record()
    every.query = list(TYPES)
    every.operator = "not"
    assert narrows({"portal_type": every})


# -- created ------------------------------------------------------------------


def test_created_ever_is_the_default() -> None:
    assert not narrows(
        form_of("created.query:record:date=1970-01-02&created.range:record=min")
    )


def test_created_range_alone_is_not_a_filter() -> None:
    assert not narrows(form_of("created.range:record=min"))


def test_created_last_week_is_a_filter() -> None:
    assert narrows(
        form_of("created.query:record:date=2026-11-18&created.range:record=min")
    )


@pytest.mark.parametrize(
    "query_string",
    [
        # Not a mapping: Plone drops it (AttributeError).
        "created=2026-01-01",
        # A query that cannot be compared with Plone's EVER.
        "created.query:record=2026-01-01&created.range:record=min",
        "created.query:record:list=2026-01-01&created.query:record:list=2026-02-01",
        # Not after EVER: DateTime compares a number as seconds since the
        # epoch.
        "created.query:record:int=5",
    ],
)
def test_created_that_plone_drops_is_not_a_filter(query_string: str) -> None:
    assert not narrows(form_of(query_string))


def test_created_a_number_after_ever_is_a_filter() -> None:
    # Not refused for its type: compared as Plone compares it.
    assert narrows(form_of("created.query:record:int=2000000000"))


# -- defaults of the caller's own page ------------------------------------------


@pytest.mark.parametrize("value", ["/plone/folder", ["/plone/folder"]])
def test_a_value_equal_to_the_callers_default_does_not_count(value: Any) -> None:
    defaults = {"path": "/plone/folder"}
    assert not narrows({"path": value}, defaults=defaults)
    assert not narrows({"path": value}, defaults={"path": ["/plone/folder"]})


def test_another_value_than_the_callers_default_counts() -> None:
    defaults = {"path": "/plone/folder"}
    assert narrows({"path": "/plone/other"}, defaults=defaults)
    assert narrows({"path": ["/plone/folder", "/plone/other"]}, defaults=defaults)
    # A value is not trimmed to look like the default.
    assert narrows({"path": " /plone/folder "}, defaults=defaults)


def test_defaults_do_not_override_what_is_never_counted() -> None:
    # All types differ from this default, and are still the form's own.
    assert not narrows(
        {"portal_type": list(TYPES)}, defaults={"portal_type": "Document"}
    )
    assert not narrows({"sort_on": "Date"}, defaults={"sort_on": "relevance"})


def test_a_default_leaves_the_other_names_counted() -> None:
    defaults = {"path": "/plone/folder"}
    assert narrows({"path": "/plone/folder", "Subject": ["harbour"]}, defaults=defaults)


def test_without_defaults_the_path_counts() -> None:
    assert narrows({"path": "/plone/folder"})


def test_empty_items_do_not_make_a_value_differ_from_the_default() -> None:
    defaults = {"path": "/plone/folder"}
    assert not narrows({"path": ["/plone/folder", ""]}, defaults=defaults)
    assert not narrows({"path": ["/plone/folder", "  "]}, defaults=defaults)
    assert not narrows(
        {"path": ["/plone/folder"]}, defaults={"path": ["/plone/folder", ""]}
    )
