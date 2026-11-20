"""What the index relies on in ZCatalog, checked on the installed version."""

from __future__ import annotations

import importlib.metadata
from typing import Any

import pytest
from BTrees.IIBTree import IIBucket
from Products.PluginIndexes.interfaces import IQueryIndex
from Products.ZCatalog.query import IndexQuery
from zope.interface import alsoProvides

from collective.lancedb.catalog.index import LanceTextIndex

from .conftest import Lance

pytestmark = pytest.mark.plone

ZCATALOG = importlib.metadata.version("Products.ZCatalog")


def test_zcatalog_version_is_recorded() -> None:
    major, minor = (int(part) for part in ZCATALOG.split(".")[:2])
    assert (major, minor) >= (7, 1), ZCATALOG


def test_index_receives_the_whole_query(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    original = LanceTextIndex._apply_index

    def spy(self: Any, request: Any, resultset: Any = None) -> Any:
        seen.append(dict(request))
        return original(self, request, resultset)

    from Products.ZCatalog.plan import PriorityMap

    monkeypatch.setattr(LanceTextIndex, "_apply_index", spy)
    # The catalog stops at the first index that finds nothing: a document
    # and a fresh plan make sure this index is asked.
    lance.doc("d0")
    PriorityMap.clear()
    lance.catalog.searchResults(SearchableText="kumquat", portal_type="Document")
    assert seen
    assert seen[-1]["allowedRolesAndUsers"]
    assert seen[-1]["SearchableText"] == "kumquat"
    assert seen[-1]["portal_type"] == "Document"


def test_adding_iqueryindex_hides_other_keys(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    records: list[Any] = []
    applied: list[Any] = []

    class WithQueryIndex(LanceTextIndex):
        def query_index(self, record: Any, resultset: Any = None) -> Any:
            records.append(record)
            return IIBucket()

        def _apply_index(self, request: Any, resultset: Any = None) -> Any:
            applied.append(request)
            return super()._apply_index(request, resultset)

    index = WithQueryIndex("SearchableText")
    alsoProvides(index, IQueryIndex)
    lance.catalog.delIndex("SearchableText")
    lance.catalog.addIndex("SearchableText", index)
    lance.catalog.searchResults(SearchableText="kumquat")
    # The index sees its own key only: the ACL tokens never reach it.
    assert applied == []
    assert [record.keys for record in records] == [["kumquat"]]
    assert not hasattr(records[0], "allowedRolesAndUsers")


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_empty_bucket_gives_empty_result(lance: Lance, count: int) -> None:
    uids = [lance.doc(f"d{i}") for i in range(3)]
    lance.match(*uids[:count])
    found = lance.search(SearchableText="kumquat", portal_type="Document")
    assert sorted(found) == [f"d{i}" for i in range(count)]


def test_none_gives_empty_result(lance: Lance, monkeypatch: pytest.MonkeyPatch) -> None:
    lance.doc("d0")
    monkeypatch.setattr(LanceTextIndex, "_apply_index", lambda *a, **k: None)
    assert lance.search(SearchableText="kumquat", portal_type="Document") == []


def test_missing_index_is_skipped_by_catalog(lance: Lance) -> None:
    lance.doc("d0")
    lance.doc("d1")
    lance.catalog.delIndex("SearchableText")
    # Without the index the key is dropped silently and every document of
    # the other condition is listed: the index is replaced, never removed.
    found = lance.search(SearchableText="kumquat", portal_type="Document")
    assert sorted(found) == ["d0", "d1"]


def test_plan_and_no_plan(lance: Lance) -> None:
    from Products.ZCatalog.plan import PriorityMap

    uids = [lance.doc(f"d{i}") for i in range(3)]
    lance.match(uids[2], uids[0])
    PriorityMap.clear()
    first = lance.search(SearchableText="kumquat", portal_type="Document")
    again = [
        lance.search(SearchableText="kumquat", portal_type="Document") for _ in range(4)
    ]
    assert first == ["d2", "d0"]
    assert all(result == first for result in again)


def test_score_order_without_sort_on(lance: Lance) -> None:
    uids = [lance.doc(f"d{i}") for i in range(4)]
    lance.match(uids[2], uids[0], uids[3], uids[1])
    assert lance.search(SearchableText="kumquat") == ["d2", "d0", "d3", "d1"]


def test_sort_on_ignores_scores(lance: Lance) -> None:
    uids = [lance.doc(f"d{i}") for i in range(4)]
    lance.match(uids[2], uids[0], uids[3], uids[1])
    assert lance.search(SearchableText="kumquat", sort_on="id") == [
        "d0",
        "d1",
        "d2",
        "d3",
    ]
    reverse = lance.search(
        SearchableText="kumquat", sort_on="id", sort_order="reverse", sort_limit=2
    )
    assert reverse[:2] == ["d3", "d2"]
    batch = lance.catalog.searchResults(
        SearchableText="kumquat", sort_on="id", b_start=1, b_size=2
    )
    # The catalog returns the batch itself and counts the whole result.
    assert [brain.getId for brain in batch] == ["d1", "d2"]
    assert batch.actual_result_count == 4


def test_weighted_intersection_with_other_scored_index(lance: Lance) -> None:
    uids = [lance.doc(f"d{i}") for i in range(3)]
    lance.portal["d1"].title = "zebra"
    lance.portal["d1"].reindexObject()
    lance.portal["d2"].title = "zebra"
    lance.portal["d2"].reindexObject()
    # The edits gave new body versions: the rows are written again.
    for uid in uids[1:]:
        lance.write_row(uid)
    lance.match(uids[0], uids[1])
    assert lance.search(SearchableText="kumquat", Title="zebra") == ["d1"]


@pytest.mark.parametrize(
    ("value", "keys"),
    [
        ("", [""]),
        ([], []),
        ({"query": []}, []),
        (None, [None]),
        ("kumquat", ["kumquat"]),
        (["a", "b"], ["a", "b"]),
        ({"query": "a"}, ["a"]),
        ({}, ()),
    ],
    ids=repr,
)
def test_index_query_keys_forms(value: Any, keys: Any) -> None:
    record = IndexQuery({"SearchableText": value}, "SearchableText", ("query",))
    assert record.keys == keys
    assert IndexQuery({}, "SearchableText", ("query",)).keys is None
