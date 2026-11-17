from __future__ import annotations

from itertools import permutations

import pytest

from collective.lancedb.indexing.outbox import merge_kinds


@pytest.mark.parametrize(
    ("kinds", "merged"),
    [
        ({"security_update"}, "security_update"),
        ({"delete"}, "delete"),
        ({"upsert", "security_update", "delete"}, "upsert"),
        ({"delete", "security_update"}, "upsert"),
    ],
)
def test_merge_table(kinds: set[str], merged: str) -> None:
    assert merge_kinds(kinds) == merged


def test_security_update_after_upsert_keeps_upsert() -> None:
    assert merge_kinds(["upsert", "security_update"]) == "upsert"


def test_merge_ignores_order() -> None:
    kinds = ["delete", "upsert", "security_update"]
    assert {merge_kinds(order) for order in permutations(kinds)} == {"upsert"}
    assert {merge_kinds(order) for order in permutations(kinds[::2])} == {"upsert"}


def test_merge_rejects_nothing_and_unknown() -> None:
    with pytest.raises(ValueError):
        merge_kinds([])
    with pytest.raises(ValueError):
        merge_kinds(["reindex"])
