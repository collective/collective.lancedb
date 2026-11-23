"""Ranges of dates: read once, given to the catalog as they were asked and
to LanceDB widened to the catalog's minutes."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Any

import pytest
from DateTime import DateTime
from Products.PluginIndexes.DateIndex.DateIndex import DateIndex
from Products.PluginIndexes.FieldIndex.FieldIndex import FieldIndex

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.predicate import compile_chunk_predicate
from collective.lancedb.backend.predicate import compile_predicate
from collective.lancedb.backend.predicate import predicate_matches
from collective.lancedb.search.dates import DateCondition
from collective.lancedb.search.dates import catalog_filters
from collective.lancedb.search.dates import query_conditions
from collective.lancedb.search.dates import ranges_for

LOW = datetime(2026, 11, 23, 10, 0, 45, tzinfo=UTC)
HIGH = datetime(2026, 11, 23, 10, 30, 20, tzinfo=UTC)


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 23, hour, minute, second, tzinfo=UTC)


class Catalog:
    def __init__(self, **indexes: Any) -> None:
        self._catalog = type("Inner", (), {"indexes": indexes})()


def date_index(name: str = "effective", **settings: Any) -> DateIndex:
    index = DateIndex(name)
    for key, value in settings.items():
        setattr(index, key, value)
    return index


# -- the ends, widened to whole minutes -------------------------------------------


def test_the_lower_end_goes_down_to_its_minute_and_the_upper_to_the_next() -> None:
    found = DateCondition("effective", (LOW, HIGH), "min:max").date_range()
    assert found == DateRange("effective", at(10, 0), at(10, 31))


@pytest.mark.parametrize(
    ("given", "low", "high"),
    [
        ("min", at(10, 0), None),
        ("max", None, at(10, 31)),
        ("minmax", at(10, 0), at(10, 31)),
        ("min:max", at(10, 0), at(10, 31)),
    ],
)
def test_the_range_is_read_as_the_catalog_reads_it(
    given: str, low: datetime | None, high: datetime | None
) -> None:
    # Two values: the smallest is the lower end, the largest the upper.
    found = DateCondition("effective", (LOW, HIGH), given).date_range()
    assert found == DateRange("effective", low, high)


def test_two_values_in_either_order_are_the_same_range() -> None:
    one = DateCondition("effective", (LOW, HIGH), "min:max").date_range()
    other = DateCondition("effective", (HIGH, LOW), "min:max").date_range()
    assert one == other


def test_a_match_gives_no_range() -> None:
    assert DateCondition("effective", (LOW,), None).date_range() is None


def test_the_same_instant_in_other_zones_is_the_same_range() -> None:
    tokyo = LOW.astimezone(timezone(timedelta(hours=9)))
    new_york = LOW.astimezone(timezone(timedelta(hours=-5)))
    found = {
        DateCondition("effective", (value,), "min").date_range()
        for value in (LOW, tokyo, new_york)
    }
    assert found == {DateRange("effective", at(10, 0), None)}


@pytest.mark.parametrize(
    ("row", "kept"),
    [
        (at(9, 59, 59), False),
        (at(10, 0, 0), True),
        # Before the given second, in the same minute: the catalog keeps it.
        (at(10, 0, 10), True),
        (at(10, 30, 50), True),
        (at(10, 31, 0), False),
        (None, True),
    ],
)
def test_rows_are_kept_as_the_catalogs_minutes_keep_them(
    row: datetime | None, kept: bool
) -> None:
    item = DateCondition("effective", (LOW, HIGH), "min:max").date_range()
    assert item is not None
    predicate = Predicate("/site", Tokens(("Anonymous",)), ANY_TIME, ranges=(item,))
    values = {
        "site_id": "/site",
        "uid": "u",
        "allowed_roles_and_users": ["Anonymous"],
        "effective": row,
        "expires": None,
    }
    from collective.lancedb.backend.predicate import chunk_predicate_matches

    assert chunk_predicate_matches(predicate, values) is kept


def test_the_clauses_keep_rows_without_a_date() -> None:
    item = DateRange("effective", at(10, 0), at(10, 31))
    found = compile_chunk_predicate(
        Predicate("/site", Tokens(("Anonymous",)), ANY_TIME, ranges=(item,))
    )
    assert "(effective IS NULL OR effective >= timestamp '2026-11-23T10:00:00" in found
    assert "(effective IS NULL OR effective < timestamp '2026-11-23T10:31:00" in found


def test_ranges_are_not_given_to_the_documents_table() -> None:
    item = DateRange("effective", at(10, 0), None)
    predicate = Predicate("/site", Tokens(("Anonymous",)), ANY_TIME, ranges=(item,))
    with pytest.raises(ValueError):
        compile_predicate(predicate)
    with pytest.raises(ValueError):
        predicate_matches(predicate, {})


@pytest.mark.parametrize("column", ["expires", "created", "effective IS NULL OR 1"])
def test_a_range_is_only_on_a_known_column(column: str) -> None:
    with pytest.raises(ValueError):
        DateRange(column, at(10, 0), None)


# -- the catalog's index decides whether LanceDB gets the range -----------------


def condition() -> DateCondition:
    return DateCondition("effective", (LOW,), "min")


@pytest.mark.parametrize("precision", [0, 1])
def test_an_index_of_whole_minutes_gets_the_range(precision: int) -> None:
    # 1 is the index's default, 0 Plone's: neither flattens the minutes.
    index = date_index(precision=precision)
    found = ranges_for([condition()], Catalog(effective=index))
    assert found == (DateRange("effective", at(10, 0), None),)


@pytest.mark.parametrize(
    "catalog",
    [
        Catalog(effective=date_index(precision=5)),
        Catalog(effective=FieldIndex("effective")),
        Catalog(),
        object(),
    ],
)
def test_other_roundings_or_indexes_get_no_range(catalog: Any) -> None:
    assert ranges_for([condition()], catalog) == ()


def test_the_catalog_gets_the_condition_as_it_was_asked() -> None:
    filters = catalog_filters(
        {
            "portal_type": "Document",
            "effective": DateCondition("effective", (LOW, HIGH), "min:max"),
        }
    )
    assert filters["portal_type"] == "Document"
    query = filters["effective"]
    assert query["range"] == "min:max"
    assert [value.asdatetime() for value in query["query"]] == [LOW, HIGH]
    match = catalog_filters({"effective": DateCondition("effective", (LOW,), None)})
    assert match["effective"] == {"query": DateTime(LOW)}


# -- the search page's query -------------------------------------------------


def page_catalog(naive_as_local: bool | None = True) -> Catalog:
    if naive_as_local is None:
        return Catalog(effective=FieldIndex("effective"))
    return Catalog(effective=date_index(index_naive_time_as_local=naive_as_local))


def test_a_query_with_a_zone_is_read() -> None:
    query = {
        "effective": {"query": DateTime("2026/11/23 10:00:45 GMT+0"), "range": "min"}
    }
    (found,) = query_conditions(query, page_catalog())
    assert found == DateCondition("effective", (at(10, 0, 45),), "min")


def test_a_form_record_is_read() -> None:
    from io import BytesIO

    from ZPublisher.HTTPRequest import HTTPRequest

    environ = {
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "REQUEST_METHOD": "GET",
        "QUERY_STRING": (
            "effective.query:record:date=2026-11-23T10:00:45%2B00:00"
            "&effective.range:record=min"
        ),
    }
    request = HTTPRequest(BytesIO(), environ, None)
    request.processInputs()
    (found,) = query_conditions(request.form, page_catalog())
    assert found.range == "min"
    assert found.values == (at(10, 0, 45),)


@pytest.mark.parametrize(
    "value",
    [
        # A match, another option, no range, three values, an unreadable one.
        DateTime("2026/11/23 10:00 GMT+0"),
        {"query": DateTime("2026/11/23 10:00 GMT+0"), "range": "min", "not": 1},
        {"query": DateTime("2026/11/23 10:00 GMT+0")},
        {"query": [DateTime("2026/11/23 10:00 GMT+0")] * 3, "range": "min:max"},
        {"query": "not a date", "range": "min"},
        {"query": DateTime("2026/11/23 10:00 GMT+0"), "range": "between"},
    ],
)
def test_queries_not_read_as_the_catalog_reads_them_get_no_range(value: Any) -> None:
    assert query_conditions({"effective": value}, page_catalog()) == []


def test_a_naive_python_datetime_follows_the_index_setting() -> None:
    naive = datetime(2026, 11, 23, 10, 0, 45)
    query = {"effective": {"query": naive, "range": "min"}}
    (as_utc,) = query_conditions(query, page_catalog(False))
    assert as_utc.values == (at(10, 0, 45),)
    (as_local,) = query_conditions(query, page_catalog(True))
    assert as_local.values == (naive.astimezone(UTC),)
    # The setting cannot be read: not given to LanceDB.
    assert query_conditions(query, page_catalog(None)) == []
