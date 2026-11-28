"""Ranges of created and modified on a real site: the rows carry the dates
as the catalog reads them, LanceDB's range never leaves out a document the
catalog returns, and the catalog has the last word."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from DateTime import DateTime
from plone.app.testing import TEST_USER_ID
from plone.app.testing import setRoles
from tests.versions import TEST_VERSION

from collective.lancedb.catalog.dates import naive_as_local
from collective.lancedb.catalog.dates import utc_like_catalog
from collective.lancedb.indexing.plone import extract_document
from collective.lancedb.search.dates import DateCondition
from plone import api

from .conftest import Site
from .conftest import gen
from .test_date_ranges import HIGH
from .test_date_ranges import LOW
from .test_date_ranges import Dated

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

DATES = {
    "before": DateTime("2026/11/23 09:59:59 GMT+0"),
    "edge-low": DateTime("2026/11/23 10:00:10 GMT+0"),
    "inside": DateTime("2026/11/23 10:15:00 GMT+0"),
    "edge-high": DateTime("2026/11/23 10:30:50 GMT+0"),
    "after": DateTime("2026/11/23 10:31:00 GMT+0"),
}


def test_a_record_carries_created_and_modified_as_the_catalog_reads_them(
    site: Site,
) -> None:
    portal = site.portal
    setRoles(portal, TEST_USER_ID, ["Manager"])
    doc = api.content.create(portal, "Document", id="page", title="page")
    doc.creation_date = DateTime("2026/03/01 09:30:00 GMT+9")
    doc.setModificationDate(DateTime("2026/04/02 10:00:00 GMT+0"))
    catalog = portal.portal_catalog
    record = extract_document(
        doc,
        catalog,
        site_id=site.site_id,
        generation=gen(1),
        uid=doc.UID(),
        body_version=TEST_VERSION,
    )
    assert record.created == datetime(2026, 3, 1, 0, 30, tzinfo=UTC)
    assert record.modified == datetime(2026, 4, 2, 10, 0, tzinfo=UTC)
    for name in ("created", "modified"):
        assert getattr(record, name) == utc_like_catalog(
            getattr(doc, name)(), naive_as_local(catalog, name)
        )


class DatedBy(Dated):
    """Documents whose ``column`` holds the date, written with every column
    the extraction gives."""

    def __init__(
        self, site: Site, monkeypatch: pytest.MonkeyPatch, column: str
    ) -> None:
        super().__init__(site, monkeypatch)
        self.column = column

    def add(self, name: str, date: Any, body: str = "search words", **kw: Any) -> None:
        from Products.CMFCore.indexing import processQueue

        doc = api.content.create(self.site.portal, "Document", id=name, title=name)
        api.content.transition(doc, "publish")
        doc.setEffectiveDate(DateTime("2020/01/01 GMT+0"))
        if self.column == "created":
            doc.creation_date = date
            doc.reindexObject(idxs=["created"])
        else:
            doc.setModificationDate(date)
            doc.reindexObject(idxs=["modified"])
        processQueue()
        uid = doc.UID()
        self.uids[name] = uid
        self.names[uid] = name
        from tests.versions import stamped

        record = extract_document(
            doc,
            self.catalog,
            site_id=self.site.site_id,
            generation=gen(1),
            uid=uid,
            body_version=TEST_VERSION,
        )
        from dataclasses import replace

        self.site.write(stamped(self.site.portal, replace(record, body=body)))

    def catalog_answer(self, condition: DateCondition) -> list[str]:
        brains = self.catalog.searchResults(
            UID=list(self.uids.values()), **{self.column: condition.catalog_query()}
        )
        return sorted(brain.getId for brain in brains)


@pytest.fixture(params=["created", "modified"])
def dated(
    request: pytest.FixtureRequest, site: Site, monkeypatch: pytest.MonkeyPatch
) -> DatedBy:
    found = DatedBy(site, monkeypatch, request.param)
    for name, value in DATES.items():
        found.add(name, value)
    found.embed()
    return found


def conditions(column: str) -> list[DateCondition]:
    return [
        DateCondition(column, (LOW, HIGH), "min:max"),
        DateCondition(column, (LOW,), "min"),
        DateCondition(column, (HIGH,), "max"),
    ]


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("number", [0, 1, 2])
def test_the_answer_is_the_catalogs_with_the_range_in_lancedb(
    dated: DatedBy, mode: str, number: int
) -> None:
    condition = conditions(dated.column)[number]
    expected = dated.catalog_answer(condition)
    dated.ranges.clear()
    assert dated.search(mode, **{dated.column: condition}) == expected
    assert dated.ranges and all(
        found == (condition.date_range(),) for found in dated.ranges
    )


def test_documents_in_the_same_minute_as_an_end_are_found(dated: DatedBy) -> None:
    condition = conditions(dated.column)[0]
    found = dated.search("hybrid", **{dated.column: condition})
    assert {"edge-low", "inside", "edge-high"} <= set(found)
    assert not {"before", "after"} & set(found)
