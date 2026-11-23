"""``@lancedb-search`` takes ranges of publication dates: ``effective.query``
(one or two ISO 8601 dates) and ``effective.range``."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import pytest
import transaction
from DateTime import DateTime

from ..entries.conftest import Site
from .test_lancedb_search import body
from .test_lancedb_search import get
from .test_lancedb_search import ids
from .test_lancedb_search import status

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def dated(site: Site) -> None:
    for name, when in (("pub1", "2020/01/01 10:00:30"), ("pub2", "2021/06/01 12:00")):
        doc = site.portal[name]
        doc.setEffectiveDate(DateTime(f"{when} GMT+0"))
        doc.reindexObject()
    transaction.commit()
    for name in ("pub1", "pub2"):
        site.write_row(name)
    transaction.commit()
    site.match("pub1", "pub2")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("effective.query=2021-01-01&effective.range=min", ["pub2"]),
        ("effective.query=2021-01-01&effective.range=max", ["pub1"]),
        (
            "effective.query=2021-12-31&effective.query=2020-01-01"
            "&effective.range=min:max",
            ["pub1", "pub2"],
        ),
        # The same minute as the date: the catalog compares whole minutes.
        ("effective.query=2020-01-01T10:00:50&effective.range=min", ["pub1", "pub2"]),
        # Another zone, the same instant.
        (
            "effective.query="
            + quote("2021-06-01T21:00+09:00")
            + "&effective.range=max",
            ["pub1", "pub2"],
        ),
        # Without a range: a match, kept for the catalog.
        ("effective.query=2021-06-01T12:00", ["pub2"]),
    ],
)
def test_keyword_search_takes_the_range(
    site: Site, query: str, expected: list[str]
) -> None:
    dated(site)
    browser = get(site, f"q=kumquat&{query}")
    assert status(browser) == 200, browser.contents
    assert sorted(ids(browser)) == expected


@pytest.mark.parametrize(
    "query",
    [
        "effective.range=min",
        "effective.query=yesterday&effective.range=min",
        "effective.query=2021-01-01&effective.range=between",
        "effective.query=2021-01-01&effective.range=min&effective.range=max",
        "effective.query=2021-01-01&effective.query=2021-01-02"
        "&effective.query=2021-01-03&effective.range=min:max",
        # Dates that cannot be moved to UTC, widened or indexed.
        "effective.query="
        + quote("0001-01-01T00:00:00+01:00")
        + "&effective.range=min",
        "effective.query=9999-12-31T23:59&effective.range=max",
        "effective.query=1001-06-01&effective.range=min",
        "effective.query=" + quote("2498-12-31T23:30-05:00") + "&effective.range=max",
    ],
)
def test_ranges_that_cannot_be_read_are_refused(site: Site, query: str) -> None:
    browser = get(site, f"q=kumquat&{query}")
    assert status(browser) == 400
    assert body(browser)["error"]["reason"] == "invalid_request"


def test_other_names_of_the_date_are_not_accepted(site: Site) -> None:
    browser = get(site, "q=kumquat&effective.foo=1")
    assert status(browser) == 400
    message: Any = body(browser)["error"]["message"]
    assert "effective.foo" in message


@pytest.mark.parametrize(
    "query",
    [
        "effective.query="
        + quote("1002-01-02T00:00:00+01:00")
        + "&effective.range=min",
        "effective.query=2498-12-31T23:59&effective.range=max",
    ],
)
def test_dates_near_the_ends_of_the_indexed_years_are_taken(
    site: Site, query: str
) -> None:
    dated(site)
    browser = get(site, f"q=kumquat&{query}")
    assert status(browser) == 200, browser.contents
    assert sorted(ids(browser)) == ["pub1", "pub2"]
