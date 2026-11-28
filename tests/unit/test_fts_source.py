"""How the full-text source reads LanceDB's answers (stub handle)."""

from __future__ import annotations

from typing import Any

import pyarrow as pa
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.fts import LanceFullTextSource
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.indexing.versions import BODY_CONTRACT

PREDICATE = Predicate(site_id="/sites/My-Site", acl=UNRESTRICTED, dates=ANY_TIME)


class StubQuery:
    def __init__(self, result: Any) -> None:
        self.result = result

    def where(self, *args: Any, **kwargs: Any) -> StubQuery:
        return self

    def select(self, columns: Any) -> StubQuery:
        return self

    def limit(self, limit: Any) -> StubQuery:
        return self

    def to_arrow(self) -> Any:
        return self.result

    def to_list(self) -> Any:
        return self.result


def scored(uids: list[str], scores: list[float]) -> Any:
    """A full-text call's result: rows of the test version."""
    return pa.table(
        {
            "uid": uids,
            "_score": scores,
            "body_version": [TEST_VERSION] * len(uids),
            "body_contract": [BODY_CONTRACT] * len(uids),
        }
    )


class StubHandle:
    def __init__(self, rows: int, result: Any) -> None:
        self.rows = rows
        self.result = result

    def count_rows(self) -> int:
        return self.rows

    def search(self, *args: Any, **kwargs: Any) -> StubQuery:
        return StubQuery(self.result)


def test_a_duplicated_uid_keeps_its_best_score() -> None:
    result = scored(["a", "b", "a"], [1.0, 2.0, 5.0])
    source = LanceFullTextSource(StubHandle(10, result), PREDICATE, EVERY_UID)
    scores, unlimited = source._call(object())()
    assert scores == {"a": 5.0, "b": 2.0}
    assert unlimited

    result = scored(["a", "a"], [5.0, 1.0])
    scores, _ = LanceFullTextSource(StubHandle(10, result), PREDICATE, EVERY_UID)._call(
        object()
    )()
    assert scores == {"a": 5.0}


def test_evidence_is_a_result_shorter_than_the_limit() -> None:
    result = scored(["a", "b"], [1.0, 1.0])
    source = LanceFullTextSource(StubHandle(1, result), PREDICATE, EVERY_UID)
    assert source.limit == 2
    assert source._call(object())()[1] is False


def test_row_stage_turns_null_into_empty_text() -> None:
    rows = [
        {
            "uid": "a",
            "title_ng": "t",
            "description_ng": None,
            "body_version": TEST_VERSION,
            "body_contract": BODY_CONTRACT,
        }
    ]
    source = LanceFullTextSource(StubHandle(1, rows), PREDICATE, EVERY_UID)
    assert source.read_title_description(["a"]) == [("a", ("t", ""))]
