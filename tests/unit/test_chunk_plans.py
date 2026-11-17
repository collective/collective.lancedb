"""The rules shared by every backend for the chunks table."""

from __future__ import annotations

import math

import pytest

from collective.lancedb.backend.chunks import DISTANCE
from collective.lancedb.backend.chunks import cosine_distance
from collective.lancedb.backend.chunks import generations_by_uid
from collective.lancedb.backend.chunks import vector_page


def test_distance_is_cosine() -> None:
    assert DISTANCE == "cosine"
    assert cosine_distance([1.0, 0.0], [2.0, 0.0]) == pytest.approx(0.0)
    assert cosine_distance([1.0, 0.0], [0.0, 3.0]) == pytest.approx(1.0)
    assert cosine_distance([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(2.0)
    assert cosine_distance([1.0, 1.0], [1.0, 0.0]) == pytest.approx(1 - math.sqrt(0.5))
    # A vector without a direction is as far as an unrelated one.
    assert cosine_distance([0.0, 0.0], [1.0, 0.0]) == 1.0
    with pytest.raises(ValueError):
        cosine_distance([1.0], [1.0, 0.0])


def test_generation_of_partly_updated_chunks_is_the_oldest() -> None:
    old, new = "0000000000000003", "0000000000000004"
    rows = [
        {"uid": "a", "generation": new},
        {"uid": "a", "generation": old},
        {"uid": "a", "generation": new},
        {"uid": "b", "generation": new},
    ]
    # Reported as up to date, "a" would never be embedded again.
    assert generations_by_uid(rows) == {"a": old, "b": new}
    assert generations_by_uid([]) == {}


def test_page_is_cut_after_ordering() -> None:
    def row(uid: str, index: int) -> dict[str, object]:
        return {
            "uid": uid,
            "generation": "0000000000000001",
            "chunk_index": index,
            "source_start": 0,
            "source_end": 1,
        }

    scored = [
        (0.5, row("b", 0)),
        (0.5, row("a", 1)),
        (0.1, row("c", 0)),
        (0.5, row("a", 0)),
    ]
    page = vector_page(scored, limit=2, offset=1)
    assert [(hit.uid, hit.chunk_index) for hit in page.hits] == [("a", 0), ("a", 1)]
    assert not page.exhausted
    assert vector_page(scored, limit=3, offset=1).exhausted
