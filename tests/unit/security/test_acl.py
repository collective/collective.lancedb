"""Reading the ACL tokens of a catalog query, and the predicates of the
search paths."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.security.acl import KEY
from collective.lancedb.security.acl import NO_TOKENS
from collective.lancedb.security.acl import AclUnreadable
from collective.lancedb.security.acl import candidate_predicate
from collective.lancedb.security.acl import display_predicate
from collective.lancedb.security.acl import index_predicate
from collective.lancedb.security.acl import read_tokens

SITE = "/sites/My-Site"

READABLE: list[tuple[Any, Any]] = [
    ("Anonymous", Tokens(("Anonymous",))),
    (["Anonymous", "user:bob"], Tokens(("Anonymous", "user:bob"))),
    (("Member",), Tokens(("Member",))),
    ({"query": "Anonymous"}, Tokens(("Anonymous",))),
    ({"query": ["a", "b"]}, Tokens(("a", "b"))),
    ({"query": ("a",), "operator": "or"}, Tokens(("a",))),
    ({"query": ["a", "b"], "operator": "and"}, Tokens(("a", "b"))),
    ({"query": []}, NO_TOKENS),
    ([], NO_TOKENS),
    ((), NO_TOKENS),
]

UNREADABLE: list[Any] = [
    {"not": "Anonymous"},
    {"query": "a", "not": "b"},
    {"query": "a", "range": "min"},
    {"operator": "or"},
    {},
    {"query": 1},
    {"query": ["a", 1]},
    {"query": None},
    {"query": "a", "operator": 1},
    {"query": "a", "operator": "not"},
    {"query": "a", "operator": "OR "},
    1,
    None,
    ["a", None],
    [b"a"],
    {"a"},
    "",
    [""],
]


TABLE: list[tuple[Any, Any]] = [
    *READABLE,
    *((value, AclUnreadable) for value in UNREADABLE),
]


@pytest.mark.parametrize(("value", "expected"), TABLE, ids=repr)
def test_read_tokens_table(value: Any, expected: Any) -> None:
    query = {KEY: value, "SearchableText": "x"}
    if expected is AclUnreadable:
        with pytest.raises(AclUnreadable):
            read_tokens(query)
    else:
        assert read_tokens(query) == expected


def test_read_tokens_missing_key_is_unrestricted() -> None:
    assert KEY == "allowedRolesAndUsers"
    assert read_tokens({"SearchableText": "x"}) is UNRESTRICTED
    assert read_tokens({}) is UNRESTRICTED
    # Only a missing key means "not filtered".
    for value in READABLE:
        assert read_tokens({KEY: value[0]}) is not UNRESTRICTED


def test_read_tokens_and_operator_returns_all_tokens() -> None:
    result = read_tokens({KEY: {"query": ["a", "b", "c"], "operator": "and"}})
    assert result == Tokens(("a", "b", "c"))


def test_read_tokens_empty_list_is_no_tokens() -> None:
    assert read_tokens({KEY: []}) is NO_TOKENS
    assert read_tokens({KEY: {"query": ()}}) is NO_TOKENS


@pytest.mark.parametrize(
    "suffixed", ["allowedRolesAndUsers_operator", "allowedRolesAndUsers_not"]
)
def test_read_tokens_suffixed_key_is_unreadable(suffixed: str) -> None:
    with pytest.raises(AclUnreadable):
        read_tokens({KEY: "Anonymous", suffixed: "and"})
    with pytest.raises(AclUnreadable):
        read_tokens({suffixed: "and"})


def test_read_tokens_does_not_change_the_query() -> None:
    query = {KEY: {"query": ["a"], "operator": "or"}}
    read_tokens(query)
    assert query == {KEY: {"query": ["a"], "operator": "or"}}


def test_index_predicate_uses_any_time() -> None:
    tokens = Tokens(("Anonymous",))
    assert index_predicate(SITE, tokens) == Predicate(SITE, tokens, ANY_TIME)
    assert index_predicate(SITE, UNRESTRICTED) == Predicate(
        SITE, UNRESTRICTED, ANY_TIME
    )
    with pytest.raises(TypeError):
        index_predicate(SITE, NO_TOKENS)  # type: ignore[arg-type]


def test_display_predicate_requires_tokens_and_uids() -> None:
    tokens = Tokens(("Anonymous",))
    assert display_predicate(SITE, tokens, ["u1", "u2"]) == Predicate(
        SITE, tokens, ANY_TIME, uids=("u1", "u2")
    )
    with pytest.raises(TypeError):
        display_predicate(SITE, UNRESTRICTED, ["u1"])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        display_predicate(SITE, tokens, [])


def test_candidate_predicate_requires_tokens() -> None:
    tokens = Tokens(("Anonymous", "user:x"))
    # Vector and hybrid search: the ACL in LanceDB, the dates left to the
    # final authorization.
    assert candidate_predicate(SITE, tokens) == Predicate(SITE, tokens, ANY_TIME)
    assert candidate_predicate(SITE, tokens).uids is None
    for wrong in (UNRESTRICTED, NO_TOKENS, ("Anonymous",), None):
        with pytest.raises(TypeError):
            candidate_predicate(SITE, wrong)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        candidate_predicate("", tokens)
