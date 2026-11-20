"""match_uids against the real and the fake backend.

Which word matches which row is defined by the full-text index and checked
with the real backend only (tests/embedded). Here every row carries the same
word (real) or every uid is scripted (fake), so that the tests check what
both must do the same way: the filter, tombstones, the missing table and the
ranks.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.versions import EVERY_UID

from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.text.ast import Term

WORD = "kumquat"
NODE = Term(WORD)


def body(n: int = 0) -> str:
    return f"{WORD} " + "filler " * n


def predicate(
    harness: Any, acl: Any = UNRESTRICTED, uids: tuple[str, ...] | None = None
) -> Predicate:
    return Predicate(site_id=harness.site_id, acl=acl, dates=ANY_TIME, uids=uids)


def matched(harness: Any, predicate: Predicate) -> set[str]:
    result = harness.backend.match_uids(
        harness.table, predicate, NODE, current=EVERY_UID
    )
    assert result.complete
    return set(result.ranks)


def test_match_uids_applies_acl_tokens(harness: Any) -> None:
    harness.write(
        harness.record("u1", body=body(), acl=("group:staff",)),
        harness.record("u2", body=body(), acl=("Anonymous", "group:staff")),
        harness.record("u3", body=body(), acl=("Anonymous",)),
        harness.record("u4", body=body(), acl=("user:alice",)),
    )
    harness.script_matches("u1", "u2", "u3", "u4")
    assert matched(harness, predicate(harness, Tokens(("group:staff",)))) == {
        "u1",
        "u2",
    }
    either = predicate(harness, Tokens(("user:alice", "Anonymous")))
    assert matched(harness, either) == {"u2", "u3", "u4"}


def test_match_uids_unrestricted_returns_all_matches(harness: Any) -> None:
    harness.write(
        harness.record("u1", body=body(), acl=("group:staff",)),
        harness.record("u2", body=body(), acl=("user:alice",)),
    )
    harness.script_matches("u1", "u2")
    assert matched(harness, predicate(harness)) == {"u1", "u2"}


def test_match_uids_never_returns_other_sites(harness: Any) -> None:
    harness.write(harness.record("u1", body=body()))
    harness.write(harness.record("u2", body=body(), site_id="/other"))
    harness.script_matches("u1", "u2")
    assert matched(harness, predicate(harness)) == {"u1"}


def test_match_uids_never_returns_tombstones(harness: Any) -> None:
    harness.write(harness.record("u1", body=body()), harness.record("u2", body=body()))
    harness.write(harness.tombstone("u2", 2))
    harness.script_matches("u1", "u2")
    assert matched(harness, predicate(harness)) == {"u1"}


def test_match_uids_respects_predicate_uids(harness: Any) -> None:
    harness.write(harness.record("u1", body=body()), harness.record("u2", body=body()))
    harness.script_matches("u1", "u2")
    assert matched(harness, predicate(harness, uids=("u2",))) == {"u2"}
    assert matched(harness, predicate(harness, uids=())) == set()


def test_match_uids_sees_acl_change_before_maintain(harness: Any) -> None:
    harness.write(harness.record("u1", body=body(), acl=("group:old",)))
    harness.write(harness.filters("u1", 2, acl=("group:new",)))
    harness.script_matches("u1")
    assert matched(harness, predicate(harness, Tokens(("group:new",)))) == {"u1"}
    assert matched(harness, predicate(harness, Tokens(("group:old",)))) == set()


def test_match_uids_on_missing_table_raises_table_missing(harness: Any) -> None:
    missing = documents_table_name("/sites/Missing-Site")
    with pytest.raises(TableMissing):
        harness.backend.match_uids(missing, predicate(harness), NODE, current=EVERY_UID)
    # An existing table without matches is an empty, complete result.
    result = harness.backend.match_uids(
        harness.table, predicate(harness), NODE, current=EVERY_UID
    )
    assert result.complete
    assert result.ranks == {}


def test_match_uids_returns_ranks_from_one(harness: Any) -> None:
    harness.write(*(harness.record(f"u{i}", body=body(i)) for i in range(5)))
    harness.script_matches(*(f"u{i}" for i in range(5)))
    result = harness.backend.match_uids(
        harness.table, predicate(harness), NODE, current=EVERY_UID
    )
    assert result.complete
    assert sorted(result.ranks) == [f"u{i}" for i in range(5)]
    assert sorted(result.ranks.values()) == [1, 2, 3, 4, 5]


def test_match_uids_returns_a_duplicated_uid_once(harness: Any) -> None:
    harness.write(harness.record("u1", body=body()))
    harness.add_raw_duplicate(harness.record("u1", body=body()))
    harness.script_matches("u1")
    result = harness.backend.match_uids(
        harness.table, predicate(harness), NODE, current=EVERY_UID
    )
    assert result.ranks == {"u1": 1}


def test_match_uids_on_the_reader_matches_the_writer(harness: Any) -> None:
    harness.write(harness.record("u1", body=body()), harness.record("u2", body=body()))
    harness.script_matches("u1", "u2")
    reader = harness.reader()
    assert set(
        reader.match_uids(
            harness.table, predicate(harness), NODE, current=EVERY_UID
        ).ranks
    ) == {
        "u1",
        "u2",
    }
