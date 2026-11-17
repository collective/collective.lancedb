"""How the full-text source reads LanceDB's answers (stub handle)."""

from __future__ import annotations

from typing import Any

import pyarrow as pa

from collective.lancedb.backend.fts import LanceFullTextSource
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate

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


class StubHandle:
    def __init__(self, rows: int, result: Any) -> None:
        self.rows = rows
        self.result = result

    def count_rows(self) -> int:
        return self.rows

    def search(self, *args: Any, **kwargs: Any) -> StubQuery:
        return StubQuery(self.result)


def test_a_duplicated_uid_keeps_its_best_score() -> None:
    result = pa.table({"uid": ["a", "b", "a"], "_score": [1.0, 2.0, 5.0]})
    source = LanceFullTextSource(StubHandle(10, result), PREDICATE)
    scores, unlimited = source._call(object())()
    assert scores == {"a": 5.0, "b": 2.0}
    assert unlimited

    result = pa.table({"uid": ["a", "a"], "_score": [5.0, 1.0]})
    scores, _ = LanceFullTextSource(StubHandle(10, result), PREDICATE)._call(object())()
    assert scores == {"a": 5.0}


def test_evidence_is_a_result_shorter_than_the_limit() -> None:
    result = pa.table({"uid": ["a", "b"], "_score": [1.0, 1.0]})
    source = LanceFullTextSource(StubHandle(1, result), PREDICATE)
    assert source.limit == 2
    assert source._call(object())()[1] is False


def test_row_stage_turns_null_into_empty_text() -> None:
    rows = [{"uid": "a", "title_ng": "t", "description_ng": None}]
    source = LanceFullTextSource(StubHandle(1, rows), PREDICATE)
    assert source.read_title_description(["a"]) == [("a", ("t", ""))]
