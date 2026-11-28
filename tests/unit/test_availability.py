from __future__ import annotations

import dataclasses
import itertools

import pytest

from collective.lancedb import reasons
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import spec_of
from collective.lancedb.vector.availability import ABSENT
from collective.lancedb.vector.availability import BUILDING
from collective.lancedb.vector.availability import READY
from collective.lancedb.vector.availability import contract_reason
from collective.lancedb.vector.availability import embed_blocker

CURRENT = contract_of(spec_of(DEFAULT_MODEL))
OTHER = dataclasses.replace(CURRENT, model_id="another/model")


def test_nothing_blocks_embedding_when_all_is_set() -> None:
    assert embed_blocker(installed=True, enabled=True, threads=1) is None
    assert embed_blocker(installed=True, enabled=True, threads=16) is None


def test_embed_blocker_checks_in_order() -> None:
    # Not installed comes before turned off, which comes before the threads.
    expected = {
        (False, False): reasons.VECTOR_NOT_INSTALLED,
        (False, True): reasons.VECTOR_NOT_INSTALLED,
        (True, False): reasons.VECTOR_DISABLED,
    }
    for installed, enabled, threads in itertools.product(
        (False, True), (False, True), (None, 4)
    ):
        blocker = embed_blocker(installed=installed, enabled=enabled, threads=threads)
        if (installed, enabled) in expected:
            assert blocker == expected[installed, enabled]
        elif threads is None:
            assert blocker == reasons.EMBEDDING_UNAVAILABLE
        else:
            assert blocker is None


def test_embed_blocker_does_not_look_at_the_chunks() -> None:
    # Whether the table is built is the search's question, not the worker's:
    # the worker embeds exactly when the table is not built yet.
    with pytest.raises(TypeError):
        embed_blocker(installed=True, enabled=True, threads=1, state=BUILDING)  # type: ignore[call-arg]


def test_states() -> None:
    assert (ABSENT, BUILDING, READY) == ("absent", "building", "ready")


@pytest.mark.parametrize("state", [ABSENT, BUILDING])
def test_unfinished_state_is_chunks_not_built(state: str) -> None:
    # A table that is only partly embedded does not answer.
    assert contract_reason(state, CURRENT, CURRENT) == reasons.CHUNKS_NOT_BUILT
    assert contract_reason(state, None, CURRENT) == reasons.CHUNKS_NOT_BUILT
    # Not built comes before the model: both are known without a model.
    assert contract_reason(state, OTHER, CURRENT) == reasons.CHUNKS_NOT_BUILT


def test_ready_state_compares_the_contract() -> None:
    assert contract_reason(READY, CURRENT, CURRENT) is None
    assert contract_reason(READY, None, CURRENT) == reasons.CHUNKS_NOT_BUILT
    assert contract_reason(READY, OTHER, CURRENT) == reasons.MODEL_MISMATCH


def test_unknown_state_does_not_answer() -> None:
    assert contract_reason("", CURRENT, CURRENT) == reasons.CHUNKS_NOT_BUILT
    assert contract_reason("done", CURRENT, CURRENT) == reasons.CHUNKS_NOT_BUILT
