"""Ranges of dates on a real site: LanceDB's range never leaves out a
document the catalog returns, and the catalog has the last word."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from DateTime import DateTime
from plone.app.testing import TEST_USER_ID
from plone.app.testing import logout
from plone.app.testing import setRoles
from tests.versions import TEST_VERSION
from tests.versions import stamped

from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.indexing.plone import extract_filter_columns
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.search import dates as dates_module
from collective.lancedb.search.dates import DateCondition
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.security.tokens import principal_tokens
from collective.lancedb.site import SearchHandle
from collective.lancedb.text.syntax import parse_catalog_text
from collective.lancedb.vector import search as search_module
from collective.lancedb.vector import service as service_module
from collective.lancedb.vector.service import ranked_hits
from collective.lancedb.vector.state import state_of
from plone import api

from .conftest import Site
from .conftest import gen

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

#: name -> effective (UTC), or None for a published document whose date
#: was taken away (the catalog indexes it with Dexterity's floor date).
DATES = {
    "before": DateTime("2026/11/23 09:59:59 GMT+0"),
    "edge-low": DateTime("2026/11/23 10:00:10 GMT+0"),
    "inside": DateTime("2026/11/23 10:15:00 GMT+0"),
    "edge-high": DateTime("2026/11/23 10:30:50 GMT+0"),
    "after": DateTime("2026/11/23 10:31:00 GMT+0"),
    "no-date": None,
}
LOW = datetime(2026, 11, 23, 10, 0, 45, tzinfo=UTC)
HIGH = datetime(2026, 11, 23, 10, 30, 20, tzinfo=UTC)


class Dated:
    """Published documents with publication dates, written as the worker
    writes them and embedded with the fake model."""

    def __init__(self, site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
        self.site = site
        portal = site.portal
        setRoles(portal, TEST_USER_ID, ["Manager"])
        api.portal.get_tool("portal_workflow").setDefaultChain(
            "simple_publication_workflow"
        )
        self.catalog = portal.portal_catalog
        self.uids: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.ranges: list[tuple[DateRange, ...]] = []
        original = site.backend.search_vector

        def spy(table: Any, predicate: Any, *args: Any, **kw: Any) -> Any:
            self.ranges.append(predicate.ranges)
            return original(table, predicate, *args, **kw)

        monkeypatch.setattr(site.backend, "search_vector", spy)
        site.setting("vector_enabled", True)

    def add(
        self,
        name: str,
        effective: DateTime | None,
        body: str = "search words",
        *,
        publish: bool = True,
    ) -> None:
        from Products.CMFCore.indexing import processQueue

        doc = api.content.create(self.site.portal, "Document", id=name, title=name)
        if publish:
            api.content.transition(doc, "publish")
        # Publishing sets the date when there is none.
        doc.setEffectiveDate(effective)
        doc.reindexObject()
        processQueue()
        uid = doc.UID()
        self.uids[name] = uid
        self.names[uid] = name
        record = DocumentRecord(
            self.site.site_id,
            uid,
            gen(1),
            name,
            None,
            body,
            extract_filter_columns(doc, self.catalog),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        self.site.write(stamped(self.site.portal, record))

    def embed(self) -> None:
        for _ in range(50):
            self.site.tick()
            state = state_of(self.site.portal)
            if state is not None and state.state == "ready":
                return
        raise AssertionError("not ready")

    def search(self, mode: str, text: str = "search", **filters: Any) -> list[str]:
        handle = SearchHandle(
            backend=self.site.backend,
            table=self.site.documents,
            site_id=self.site.site_id,
            freshness=None,  # type: ignore[arg-type]
        )
        request = SearchRequest(text=text, mode=mode, filters=filters)
        parsed = None if mode == "vector" else parse_catalog_text(text)
        ranked = ranked_hits(
            handle, self.catalog, request, parsed, principal_tokens(self.catalog)
        )
        return sorted(self.names[hit.uid] for hit in ranked.hits)

    def catalog_answer(self, condition: DateCondition) -> list[str]:
        brains = self.catalog.searchResults(
            UID=list(self.uids.values()), effective=condition.catalog_query()
        )
        return sorted(brain.getId for brain in brains)


@pytest.fixture
def dated(site: Site, monkeypatch: pytest.MonkeyPatch) -> Dated:
    found = Dated(site, monkeypatch)
    for name, effective in DATES.items():
        found.add(name, effective)
    found.embed()
    return found


CONDITIONS = [
    DateCondition("effective", (LOW, HIGH), "min:max"),
    DateCondition("effective", (LOW,), "min"),
    DateCondition("effective", (HIGH,), "max"),
    # Before the floor date the catalog keeps for documents without one.
    DateCondition("effective", (datetime(1960, 1, 1, tzinfo=UTC),), "min"),
]


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("condition", CONDITIONS)
def test_the_answer_is_the_catalogs_with_the_range_in_lancedb(
    dated: Dated, mode: str, condition: DateCondition
) -> None:
    expected = dated.catalog_answer(condition)
    dated.ranges.clear()
    assert dated.search(mode, effective=condition) == expected
    # LanceDB was asked with the range.
    assert dated.ranges and all(
        found == (condition.date_range(),) for found in dated.ranges
    )


def test_documents_in_the_same_minute_as_an_end_are_found(dated: Dated) -> None:
    condition = CONDITIONS[0]
    found = dated.search("hybrid", effective=condition)
    # The catalog compares whole minutes: these are inside.
    assert {"edge-low", "inside", "edge-high"} <= set(found)
    assert not {"before", "after"} & set(found)


def test_a_document_without_a_date_is_left_to_the_catalog(dated: Dated) -> None:
    # Its row has no date: LanceDB keeps it whatever the range, and the
    # catalog decides by the floor date it indexed.
    for condition in CONDITIONS:
        catalog = dated.catalog_answer(condition)
        assert ("no-date" in dated.search("vector", effective=condition)) == (
            "no-date" in catalog
        )


def test_the_catalog_has_the_last_word(
    dated: Dated, monkeypatch: pytest.MonkeyPatch
) -> None:
    condition = CONDITIONS[0]
    expected = dated.catalog_answer(condition)
    # A range in LanceDB that is wrong (wider than asked, or none) never
    # lets a document outside the catalog's range through.
    wide = DateRange("effective", datetime(2000, 1, 1, tzinfo=UTC), None)
    monkeypatch.setattr(service_module, "ranges_for", lambda *args: (wide,))
    assert dated.search("vector", effective=condition) == expected
    monkeypatch.setattr(service_module, "ranges_for", lambda *args: ())
    assert dated.search("hybrid", effective=condition) == expected


def test_a_match_is_given_to_the_catalog_only(dated: Dated) -> None:
    condition = DateCondition(
        "effective", (datetime(2026, 11, 23, 10, 15, tzinfo=UTC),), None
    )
    dated.ranges.clear()
    assert dated.search("vector", effective=condition) == ["inside"]
    assert dated.ranges and all(found == () for found in dated.ranges)


def test_an_index_of_another_rounding_gets_no_range(dated: Dated) -> None:
    index = dated.catalog._catalog.indexes["effective"]
    index.precision = 5
    try:
        dated.ranges.clear()
        condition = CONDITIONS[1]
        assert dated.search("vector", effective=condition) == dated.catalog_answer(
            condition
        )
        assert dated.ranges and all(found == () for found in dated.ranges)
    finally:
        del index.precision


def test_a_narrow_range_finds_documents_past_the_candidate_budget(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated = Dated(site, monkeypatch)
    for number in range(4):
        dated.add(f"near-{number}", DateTime("2020/01/01 GMT+0"), "search search")
    # In the range, not near the query, and no keyword of it.
    dated.add("far", DateTime("2026/11/23 10:15 GMT+0"), "pears plums")
    dated.embed()
    # One round of two chunks: the near documents fill it.
    monkeypatch.setattr(search_module, "MAX_CHUNK_CANDIDATES", 2)
    monkeypatch.setattr(search_module, "MAX_ROUNDS", 1)
    condition = CONDITIONS[0]
    assert dated.search("vector", effective=condition) == ["far"]
    monkeypatch.setattr(service_module, "ranges_for", lambda *args: ())
    assert dated.search("vector", effective=condition) == []


def test_the_acl_and_the_current_body_still_hold_in_the_range(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing.outbox import get_outbox

    dated = Dated(site, monkeypatch)
    # In the past: an anonymous user may see what is published.
    inside = DateTime("2020/01/01 10:15 GMT+0")
    dated.add("seen", inside)
    dated.add("private", inside, publish=False)
    dated.add("edited", inside)
    dated.embed()
    # Edited since it was embedded: its chunks are of another body.
    get_outbox(site.portal).body_versions[dated.uids["edited"]] = TEST_VERSION + 1
    condition = DateCondition(
        "effective",
        (datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 2, tzinfo=UTC)),
        "min:max",
    )
    logout()
    assert dated.search("vector", effective=condition) == ["seen"]


def test_dates_reach_the_catalog_in_vector_and_hybrid(dated: Dated) -> None:
    # A condition the catalog applies whether LanceDB narrows or not.
    for mode in ("vector", "hybrid"):
        assert dated.search(mode, effective=CONDITIONS[2]) == dated.catalog_answer(
            CONDITIONS[2]
        )


def test_the_dates_module_is_what_the_service_reads(dated: Dated) -> None:
    # The service reads the ranges through the one module.
    assert service_module.ranges_for is dates_module.ranges_for
