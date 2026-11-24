"""The filter allowlist and the limits of the final authorization."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.security import authorizer
from collective.lancedb.security.authorizer import ALLOWED_KEYS
from collective.lancedb.security.authorizer import MAX_CANDIDATES
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.authorizer import InvalidFilter
from collective.lancedb.security.authorizer import TooManyCandidates
from collective.lancedb.security.authorizer import validate_filters

ACCEPTED: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({}, {}),
    ({"portal_type": "Document"}, {"portal_type": "Document"}),
    (
        {"portal_type": ("Document", "News Item")},
        {"portal_type": ["Document", "News Item"]},
    ),
    ({"review_state": ["published"]}, {"review_state": ["published"]}),
    ({"path": "/plone/folder"}, {"path": "/plone/folder"}),
    (
        {"path": {"query": "/plone/f", "depth": 1}},
        {"path": {"query": "/plone/f", "depth": 1}},
    ),
    ({"path": {"query": ["/a", "/b"]}}, {"path": {"query": ["/a", "/b"]}}),
    ({"Language": "en", "Subject": ["x"]}, {"Language": "en", "Subject": ["x"]}),
]

REFUSED: list[dict[str, Any]] = [
    {"portal_type": {"not": "Document"}},
    {"portal_type": {"query": "Document", "operator": "or"}},
    {"review_state": {"query": "a", "range": "min"}},
    {"portal_type": None},
    {"portal_type": 1},
    {"portal_type": []},
    {"portal_type": ["a", 1]},
    {"path": {"query": "/a", "depth": "1"}},
    {"path": {"query": "/a", "depth": True}},
    {"path": {"depth": 1}},
    {"path": {"query": "/a", "navtree": True}},
    {"path": {"query": None}},
]


TABLE: list[tuple[dict[str, Any], Any]] = [
    *ACCEPTED,
    *((filters, InvalidFilter) for filters in REFUSED),
]


@pytest.mark.parametrize(("filters", "expected"), TABLE, ids=repr)
def test_validate_filters_table(filters: dict[str, Any], expected: Any) -> None:
    if expected is InvalidFilter:
        with pytest.raises(InvalidFilter):
            validate_filters(filters)
    else:
        assert validate_filters(filters) == expected


def test_validate_filters_returns_a_copy() -> None:
    filters = {"portal_type": ["Document"], "path": {"query": "/a", "depth": 0}}
    checked = validate_filters(filters)
    checked["portal_type"].append("x")
    checked["path"]["depth"] = 5
    assert filters == {"portal_type": ["Document"], "path": {"query": "/a", "depth": 0}}


@pytest.mark.parametrize(
    "key",
    [
        "show_inactive",
        "effectiveRange",
        "allowedRolesAndUsers",
        "UID",
        "SearchableText",
        "sort_on",
        "sort_order",
        "sort_limit",
        "b_start",
        "b_size",
    ],
)
def test_authorizer_refuses_unknown_keys(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert key not in ALLOWED_KEYS
    with pytest.raises(InvalidFilter):
        validate_filters({key: "x"})
    asked: list[Any] = []
    monkeypatch.setattr(
        authorizer, "restricted_search", lambda *a, **k: asked.append(k) or []
    )
    with pytest.raises(InvalidFilter):
        FinalAuthorizer(object()).authorize(["u1"], filters={key: "x"})
    # Checked even when there is nothing to authorize.
    with pytest.raises(InvalidFilter):
        FinalAuthorizer(object()).authorize([], filters={key: "x"})
    assert asked == []


def test_authorize_refuses_more_than_max_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []
    monkeypatch.setattr(
        authorizer, "restricted_search", lambda *a, **k: asked.append(k) or []
    )
    with pytest.raises(TooManyCandidates):
        FinalAuthorizer(object()).authorize(
            [f"u{i}" for i in range(MAX_CANDIDATES + 1)], filters={}
        )
    assert asked == []
    FinalAuthorizer(object()).authorize(
        [f"u{i}" for i in range(MAX_CANDIDATES)], filters={}
    )
    assert len(asked) == MAX_CANDIDATES // authorizer.AUTH_CHUNK


def test_no_uids_asks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []
    monkeypatch.setattr(
        authorizer, "restricted_search", lambda *a, **k: asked.append(k) or []
    )
    assert FinalAuthorizer(object()).authorize([], filters={}) == []
    assert asked == []


class Brain:
    def __init__(self, uid: str) -> None:
        self.UID = uid


def test_authorize_deduplicates_uids_keeping_first_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []

    def search(catalog: Any, **kw: Any) -> list[Brain]:
        asked.append(list(kw["UID"]))
        return [Brain(uid) for uid in reversed(kw["UID"])]

    monkeypatch.setattr(authorizer, "restricted_search", search)
    hits = FinalAuthorizer(object()).authorize(["b", "a", "b", "c", "a"], filters={})
    assert [hit.uid for hit in hits] == ["b", "a", "c"]
    assert asked == [["b", "a", "c"]]


def test_authorize_validates_filters_even_without_uids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(authorizer, "restricted_search", lambda *a, **k: [])
    with pytest.raises(InvalidFilter):
        FinalAuthorizer(object()).authorize([], filters={"sort_on": "id"})
    with pytest.raises(InvalidFilter):
        FinalAuthorizer(object()).authorize([], filters={"path": {"depth": 1}})


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ({"query": "/a"}, True),
        ({"query": "/a", "depth": 0}, True),
        ({"query": ["/a", "/b"], "depth": -1}, True),
        ({"depth": 1}, False),
        ({"query": "/a", "depth": "1"}, False),
        ({"query": "/a", "depth": True}, False),
        ({"query": "/a", "navtree": True}, False),
        ({"query": None}, False),
        ({"query": []}, False),
    ],
    ids=repr,
)
def test_path_filter_dict_shapes(value: dict[str, Any], accepted: bool) -> None:
    if accepted:
        query = value["query"]
        expected = {**value, "query": list(query) if isinstance(query, list) else query}
        assert validate_filters({"path": value}) == {"path": expected}
    else:
        with pytest.raises(InvalidFilter):
            validate_filters({"path": value})


def test_a_refused_key_is_named_cut_to_fifty_characters() -> None:
    key = "k" * 80
    with pytest.raises(InvalidFilter) as caught:
        validate_filters({key: "valueone"})
    assert str(caught.value) == f"filter {'k' * 50 + '...'!r} is not allowed"
    with pytest.raises(InvalidFilter) as caught:
        validate_filters({"Subject": {"valueone": 1}})
    assert "valueone" not in str(caught.value)


def test_a_short_refused_key_is_named_whole() -> None:
    with pytest.raises(InvalidFilter) as caught:
        validate_filters({"Creator": "valueone"})
    assert str(caught.value) == "filter 'Creator' is not allowed"
