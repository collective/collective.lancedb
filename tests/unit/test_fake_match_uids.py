"""The scripted full-text matches of the fake backend."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime

import pytest
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Term
from collective.lancedb.text.fulltext import INCOMPLETE

SITE = "/sites/My-Site"
TABLE = documents_table_name(SITE)
PREDICATE = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME)


def backend_with(*uids: str) -> FakeBackend:
    backend = FakeBackend()
    backend.ensure_table(TABLE)
    backend.apply(
        TABLE,
        WriteBatch(
            upserts=tuple(
                DocumentRecord(
                    SITE,
                    uid,
                    "0" * 15 + "1",
                    "t",
                    None,
                    "b",
                    FilterColumns(("Anonymous",), None, None),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in uids
            ),
            indexed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )
    return backend


def test_unscripted_table_matches_nothing() -> None:
    result = backend_with("a").match_uids(
        TABLE, PREDICATE, Term("x"), current=EVERY_UID
    )
    assert result.complete
    assert result.ranks == {}


def test_scripted_order_is_the_rank_order() -> None:
    backend = backend_with("a", "b", "c")
    backend.script_matches(TABLE, ["c", "a", "missing"])
    result = backend.match_uids(TABLE, PREDICATE, Term("x"), current=EVERY_UID)
    assert result.ranks == {"c": 1, "a": 2}


def test_node_is_not_looked_at_but_recorded() -> None:
    backend = backend_with("a")
    backend.script_matches(TABLE, ["a"])
    node = All((Term("x"), Not(Term("y"))))
    assert backend.match_uids(TABLE, PREDICATE, node, current=EVERY_UID).ranks == {
        "a": 1
    }
    assert backend.match_calls == [(TABLE, PREDICATE, node)]


def test_reason_makes_an_incomplete_result() -> None:
    backend = backend_with("a")
    backend.script_matches(TABLE, ["a"], reason=INCOMPLETE)
    result = backend.match_uids(TABLE, PREDICATE, Term("x"), current=EVERY_UID)
    assert (result.complete, result.reason, dict(result.ranks)) == (
        False,
        INCOMPLETE,
        {},
    )


def test_error_is_raised() -> None:
    backend = backend_with("a")
    backend.script_matches(TABLE, ["a"], error=BackendUnavailable("down"))
    with pytest.raises(BackendUnavailable):
        backend.match_uids(TABLE, PREDICATE, Term("x"), current=EVERY_UID)


def test_node_must_be_a_query() -> None:
    with pytest.raises(ValueError):
        backend_with("a").match_uids(TABLE, PREDICATE, "x", current=EVERY_UID)  # type: ignore[arg-type]


def test_reader_sees_the_script_of_its_source() -> None:
    backend = backend_with("a")
    backend.script_matches(TABLE, ["a"])
    reader = FakeBackend(read_only=True, source=backend)
    assert reader.match_uids(TABLE, PREDICATE, Term("x"), current=EVERY_UID).ranks == {
        "a": 1
    }
