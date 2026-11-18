from __future__ import annotations

from collective.lancedb.backend.records import VectorHit
from collective.lancedb.vector.search import DocumentVectorHit
from collective.lancedb.vector.search import aggregate_by_uid

GEN = "0000000000000001"


def hit(uid: str, index: int, distance: float) -> VectorHit:
    return VectorHit(uid, GEN, index, distance, index * 100, index * 100 + 50)


def test_nearest_chunk_represents_document() -> None:
    documents = aggregate_by_uid(
        [hit("a", 0, 0.5), hit("b", 3, 0.2), hit("a", 2, 0.1), hit("a", 1, 0.3)]
    )
    assert documents == [
        DocumentVectorHit("a", 0.1, 2, 200, 250),
        DocumentVectorHit("b", 0.2, 3, 300, 350),
    ]
    # Not the mean and not the sum of the chunks: many middling chunks do
    # not beat one near chunk.
    many = [hit("long", index, 0.3) for index in range(10)]
    assert [d.uid for d in aggregate_by_uid([*many, hit("short", 0, 0.2)])] == [
        "short",
        "long",
    ]


def test_tie_uses_lower_chunk_index() -> None:
    for order in ([4, 1, 7], [7, 4, 1], [1, 7, 4]):
        (document,) = aggregate_by_uid([hit("a", index, 0.25) for index in order])
        assert (document.chunk_index, document.source_start) == (1, 100)


def test_order_is_distance_then_uid() -> None:
    hits = [hit("c", 0, 0.2), hit("a", 0, 0.2), hit("b", 0, 0.1), hit("d", 0, 0.3)]
    assert [d.uid for d in aggregate_by_uid(hits)] == ["b", "a", "c", "d"]
    assert [d.uid for d in aggregate_by_uid(reversed(hits))] == ["b", "a", "c", "d"]
    assert aggregate_by_uid([]) == []
    assert aggregate_by_uid(iter(hits)) == aggregate_by_uid(hits)
