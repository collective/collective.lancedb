"""``@lancedb-search`` takes ranges of ``created`` and ``modified`` as it
takes those of ``effective``."""

from __future__ import annotations

import pytest
import transaction
from DateTime import DateTime

from ..entries.conftest import Site
from .test_lancedb_search import get
from .test_lancedb_search import ids
from .test_lancedb_search import status

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def dated(site: Site, column: str) -> None:
    for name, when in (("pub1", "2020/01/01 10:00:30"), ("pub2", "2021/06/01 12:00")):
        doc = site.portal[name]
        value = DateTime(f"{when} GMT+0")
        if column == "created":
            doc.creation_date = value
        else:
            doc.setModificationDate(value)
        doc.reindexObject(idxs=[column])
    transaction.commit()
    for name in ("pub1", "pub2"):
        site.write_row(name)
    transaction.commit()
    site.match("pub1", "pub2")


@pytest.mark.parametrize("column", ["created", "modified"])
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("{c}.query=2021-01-01&{c}.range=min", ["pub2"]),
        ("{c}.query=2021-01-01&{c}.range=max", ["pub1"]),
        ("{c}.query=2020-01-01T10:00:50&{c}.range=min", ["pub1", "pub2"]),
    ],
)
def test_keyword_search_takes_the_range(
    site: Site, column: str, query: str, expected: list[str]
) -> None:
    dated(site, column)
    browser = get(site, "q=kumquat&" + query.format(c=column))
    assert status(browser) == 200, browser.contents
    assert sorted(ids(browser)) == expected


@pytest.mark.parametrize("column", ["created", "modified"])
def test_a_range_that_cannot_be_read_is_refused(site: Site, column: str) -> None:
    browser = get(site, f"q=kumquat&{column}.query=yesterday&{column}.range=min")
    assert status(browser) == 400
