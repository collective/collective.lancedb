from __future__ import annotations

import pytest

from collective.lancedb.generation import GENERATION_LENGTH
from collective.lancedb.generation import tid_to_generation
from collective.lancedb.generation import validate_generation


def test_tid_round_trip_keeps_zero_padding() -> None:
    tid = (5).to_bytes(8, "big")
    generation = tid_to_generation(tid)
    assert generation == "0000000000000005"
    assert len(generation) == GENERATION_LENGTH
    assert bytes.fromhex(generation) == tid


def test_string_order_equals_numeric_order() -> None:
    numbers = [0, 9, 10, 255, 256, 2**40, 2**63 + 1]
    generations = [tid_to_generation(n.to_bytes(8, "big")) for n in numbers]
    assert sorted(generations) == generations
    assert tid_to_generation((10).to_bytes(8, "big")) > tid_to_generation(
        (9).to_bytes(8, "big")
    )


@pytest.mark.parametrize(
    "value",
    ["000000000000000A", "5", "00000000000000005", "000000000000000g", ""],
)
def test_validate_rejects_uppercase_and_wrong_length(value: str) -> None:
    with pytest.raises(ValueError):
        validate_generation(value)


def test_validate_accepts_a_generation() -> None:
    validate_generation("03f1a2b3c4d5e6f7")


def test_tid_must_have_eight_bytes() -> None:
    with pytest.raises(ValueError):
        tid_to_generation(b"\x00" * 7)
    with pytest.raises(TypeError):
        tid_to_generation("0" * 8)  # type: ignore[arg-type]
