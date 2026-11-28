from __future__ import annotations

from dataclasses import dataclass

import pytest

from collective.lancedb.vector.hybrid import RRF_K
from collective.lancedb.vector.hybrid import fuse
from collective.lancedb.vector.service import DEPTH
from collective.lancedb.vector.service import MAX_DEPTH
from collective.lancedb.vector.service import DepthExceeded
from collective.lancedb.vector.service import Side
from collective.lancedb.vector.service import fetch_depth
from collective.lancedb.vector.service import rank_hybrid
from collective.lancedb.vector.service import rank_vector


@dataclass(frozen=True)
class Hit:
    """Stands in for an authorized hit: all the fusion reads is ``uid``."""

    uid: str
    source: str = ""


def hits(*uids: str, source: str = "") -> list[Hit]:
    return [Hit(uid, source) for uid in uids]


def uids(items: object) -> list[str]:
    return [item.uid for item in items]  # type: ignore[attr-defined]


def test_constants() -> None:
    assert RRF_K == 60
    assert MAX_DEPTH == 100
    assert DEPTH == 101


def test_rrf_score_formula() -> None:
    fused = fuse(hits("a", "b", "c"), hits("c", "a", "d"))
    by_uid = {item.hit.uid: item for item in fused}
    # score = sum of 1 / (k + rank), ranks counted from 1, no weights.
    assert by_uid["a"].score == pytest.approx(1 / 61 + 1 / 62)
    assert by_uid["b"].score == pytest.approx(1 / 62)
    assert by_uid["c"].score == pytest.approx(1 / 63 + 1 / 61)
    assert by_uid["d"].score == pytest.approx(1 / 63)
    assert (by_uid["a"].keyword_rank, by_uid["a"].vector_rank) == (1, 2)
    assert (by_uid["b"].keyword_rank, by_uid["b"].vector_rank) == (2, None)
    assert (by_uid["d"].keyword_rank, by_uid["d"].vector_rank) == (None, 3)
    assert uids(item.hit for item in fused) == ["a", "c", "b", "d"]

    # Another k changes the scores, so the default is the constant.
    assert fuse(hits("a"), hits(), k=1)[0].score == pytest.approx(1 / 2)
    assert fuse(hits("a"), hits())[0].score == pytest.approx(1 / (RRF_K + 1))


def test_sides_have_the_same_weight() -> None:
    fused = fuse(hits("k1", "k2"), hits("v1", "v2"))
    assert fused[0].score == fused[1].score
    assert fused[2].score == fused[3].score
    assert uids(item.hit for item in fused) == ["k1", "v1", "k2", "v2"]


def test_document_in_both_lists_ranks_first() -> None:
    keyword = hits("k1", "k2", "both", "k3")
    vector = hits("v1", "v2", "v3", "both")
    fused = fuse(keyword, vector)
    assert fused[0].hit.uid == "both"
    assert fused[0].keyword_rank == 3
    assert fused[0].vector_rank == 4


def test_tie_broken_by_uid() -> None:
    # Rank 1 on either side scores the same; the uid decides, every time.
    assert uids(i.hit for i in fuse(hits("b"), hits("a"))) == ["a", "b"]
    assert uids(i.hit for i in fuse(hits("a"), hits("b"))) == ["a", "b"]
    first = fuse(hits("z", "y", "x"), hits("c", "b", "a"))
    again = fuse(hits("z", "y", "x"), hits("c", "b", "a"))
    assert uids(i.hit for i in first) == ["c", "z", "b", "y", "a", "x"]
    assert first == again


def test_hit_of_the_keyword_side_is_kept_for_a_document_in_both() -> None:
    fused = fuse(hits("a", source="keyword"), hits("a", source="vector"))
    assert [item.hit.source for item in fused] == ["keyword"]


def test_uid_twice_in_one_list_is_an_error() -> None:
    with pytest.raises(ValueError):
        fuse(hits("a", "a"), hits())
    with pytest.raises(ValueError):
        fuse(hits(), hits("b", "c", "b"))


def _page(keyword: list[Hit], vector: list[Hit], offset: int, limit: int) -> list[str]:
    """One page, as the search service cuts it from the ranked hits."""
    depth = fetch_depth(offset, limit)
    ranked = rank_hybrid(
        Side(keyword[:depth], truncated=False), Side(vector[:depth], truncated=False)
    )
    return uids(ranked.hits[offset : offset + limit])


def test_pages_concatenate_to_the_same_order() -> None:
    # Documents deep in one list are near the top of the other one, so a
    # fusion that looked only as deep as the page would order them differently.
    keyword = hits(*(f"doc{number:03d}" for number in range(150)))
    vector = hits(*(f"doc{number:03d}" for number in reversed(range(120))))
    whole = _page(keyword, vector, 0, 100)
    pages = [_page(keyword, vector, offset, 25) for offset in (0, 25, 50, 75)]
    assert len(whole) == 100
    assert [uid for page in pages for uid in page] == whole
    assert len(set(whole)) == 100


def test_depth_does_not_depend_on_the_page() -> None:
    assert fetch_depth(0, 1) == DEPTH
    assert fetch_depth(0, 100) == DEPTH
    assert fetch_depth(75, 25) == DEPTH
    assert fetch_depth(99, 1) == DEPTH


def test_depth_over_100_is_invalid_request() -> None:
    for offset, limit in ((0, 101), (1, 100), (100, 1), (76, 25), (1000, 10)):
        with pytest.raises(DepthExceeded) as caught:
            fetch_depth(offset, limit)
        # The message names the limit, for the response.
        assert "100" in str(caught.value)
        assert str(caught.value).endswith("offset + limit must not exceed 100")


def test_depth_refusal_uses_the_names_given() -> None:
    with pytest.raises(DepthExceeded) as caught:
        fetch_depth(100, 1, names=("b_start", "b_size"))
    assert str(caught.value).endswith("b_start + b_size must not exceed 100")


def test_ranked_hits_stop_at_depth() -> None:
    keyword = hits(*(f"k{number:03d}" for number in range(150)))
    vector = hits(*(f"v{number:03d}" for number in range(150)))
    ranked = rank_hybrid(Side(keyword, truncated=False), Side(vector, truncated=False))
    assert len(ranked.hits) == DEPTH
    assert not ranked.truncated
    alone = rank_vector(Side(vector, truncated=False))
    assert uids(alone.hits) == uids(vector[:DEPTH])


def test_empty_vector_side_keeps_keyword_order() -> None:
    keyword = hits("m", "a", "z", "b")
    ranked = rank_hybrid(Side(keyword, truncated=False), Side([], truncated=False))
    assert uids(ranked.hits) == ["m", "a", "z", "b"]
    assert not ranked.truncated
    fused = fuse(keyword, [])
    assert [item.vector_rank for item in fused] == [None] * 4
    assert [item.keyword_rank for item in fused] == [1, 2, 3, 4]


def test_empty_keyword_side_keeps_vector_order() -> None:
    vector = hits("m", "a", "z")
    ranked = rank_hybrid(Side([], truncated=False), Side(vector, truncated=False))
    assert uids(ranked.hits) == ["m", "a", "z"]


@pytest.mark.parametrize(
    ("keyword_truncated", "vector_truncated", "expected"),
    [
        (False, False, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
def test_truncated_side_is_reported(
    keyword_truncated: bool, vector_truncated: bool, expected: bool
) -> None:
    # A side that ran short is fused with what it has, and the result says
    # that it is not the whole ranking.
    ranked = rank_hybrid(
        Side(hits("a", "b"), truncated=keyword_truncated),
        Side(hits("b", "c"), truncated=vector_truncated),
    )
    assert uids(ranked.hits) == ["b", "a", "c"]
    assert ranked.truncated is expected


def test_truncated_vector_mode_is_reported() -> None:
    assert rank_vector(Side(hits("a"), truncated=True)).truncated
    assert not rank_vector(Side(hits("a"), truncated=False)).truncated
