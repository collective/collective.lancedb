from __future__ import annotations

import math
from array import array

import pytest

from collective.lancedb.embedding.provider import NORMALIZATION
from collective.lancedb.embedding.provider import EmbeddingDimensionMismatch
from collective.lancedb.embedding.provider import EmbeddingInputTooLong
from collective.lancedb.embedding.provider import EmbeddingNotNormalizable
from collective.lancedb.embedding.provider import check_token_count
from collective.lancedb.embedding.provider import finish_vector
from collective.lancedb.embedding.provider import l2_normalize


def norm(vector: list[float]) -> float:
    return math.sqrt(sum(value * value for value in vector))


def test_normalization_name() -> None:
    assert NORMALIZATION == "l2"


def test_result_has_unit_length() -> None:
    assert l2_normalize([3.0, 4.0]) == pytest.approx([0.6, 0.8])
    vector = [float(number % 7 - 3) for number in range(384)]
    result = l2_normalize(vector)
    assert norm(result) == pytest.approx(1.0, abs=1e-12)
    # The direction is kept.
    scale = norm(vector)
    assert result == pytest.approx([value / scale for value in vector])


def test_normalized_input_is_unchanged() -> None:
    assert l2_normalize([1.0, 0.0, 0.0]) == [1.0, 0.0, 0.0]
    once = l2_normalize([0.2, -0.5, 0.7])
    assert l2_normalize(once) == pytest.approx(once, abs=1e-15)


def test_result_is_a_new_list_of_floats() -> None:
    source = array("f", [3.0, 4.0])
    result = l2_normalize(source)
    assert type(result) is list
    assert all(type(value) is float for value in result)
    assert list(source) == [3.0, 4.0]
    assert l2_normalize([3, 4]) == pytest.approx([0.6, 0.8])


def test_very_large_and_very_small_values_do_not_overflow() -> None:
    assert l2_normalize([1e200, 1e200]) == pytest.approx([math.sqrt(0.5)] * 2)
    assert l2_normalize([1e-200, 1e-200]) == pytest.approx([math.sqrt(0.5)] * 2)


@pytest.mark.parametrize(
    "vector",
    [[0.0, 0.0], [], [math.nan, 1.0], [math.inf, 1.0], [-math.inf, 0.0]],
)
def test_vector_without_direction_is_refused(vector: list[float]) -> None:
    # Never hand out NaN or a zero vector as if it were a unit vector.
    with pytest.raises(EmbeddingNotNormalizable):
        l2_normalize(vector)


def test_finish_checks_dimension_then_normalizes() -> None:
    assert finish_vector([3.0, 4.0], dimension=2) == pytest.approx([0.6, 0.8])
    with pytest.raises(EmbeddingDimensionMismatch) as caught:
        finish_vector([3.0, 4.0], dimension=3)
    assert "2" in str(caught.value) and "3" in str(caught.value)
    with pytest.raises(EmbeddingDimensionMismatch):
        finish_vector([1.0, 0.0, 0.0, 0.0], dimension=3)
    # A wrong length is reported as such, also for a vector of zeros.
    with pytest.raises(EmbeddingDimensionMismatch):
        finish_vector([0.0], dimension=2)


def test_token_count_over_the_limit_is_refused() -> None:
    check_token_count(0, limit=512)
    check_token_count(512, limit=512)
    with pytest.raises(EmbeddingInputTooLong) as caught:
        check_token_count(513, limit=512)
    assert "513" in str(caught.value) and "512" in str(caught.value)
