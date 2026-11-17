from __future__ import annotations

import dataclasses
import importlib
import sys

import pytest

from collective.lancedb.embedding.contract import CHUNKS_SCHEMA
from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.contract import check
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import spec_of
from collective.lancedb.vector.chunker import CHUNKER_VERSION

CURRENT = contract_of(spec_of(DEFAULT_MODEL))


def test_contract_of_the_default_model() -> None:
    assert CHUNKS_SCHEMA == "chunks-1"
    assert contract_of(spec_of(DEFAULT_MODEL)) == EmbeddingContract(
        model_id="intfloat/multilingual-e5-small",
        dimension=384,
        normalization="l2",
        chunks_schema="chunks-1",
        chunker="sentence-1",
    )
    assert CURRENT.chunker == CHUNKER_VERSION


def test_same_contract_passes() -> None:
    assert check(CURRENT, CURRENT) is None
    assert check(dataclasses.replace(CURRENT), CURRENT) is None


def test_missing_record_is_chunks_not_built() -> None:
    assert check(None, CURRENT) == "chunks_not_built"


def test_changed_model_is_model_mismatch() -> None:
    other = dataclasses.replace(CURRENT, model_id="another/model")
    assert check(CURRENT, other) == "model_mismatch"
    assert check(other, CURRENT) == "model_mismatch"


def test_changed_chunker_is_model_mismatch() -> None:
    recorded = dataclasses.replace(CURRENT, chunker="sentence-0")
    assert check(recorded, CURRENT) == "model_mismatch"


@pytest.mark.parametrize(
    "change",
    [{"dimension": 768}, {"normalization": "none"}, {"chunks_schema": "chunks-0"}],
)
def test_any_changed_field_is_model_mismatch(change: dict[str, object]) -> None:
    recorded = dataclasses.replace(CURRENT, **change)  # type: ignore[arg-type]
    assert check(recorded, CURRENT) == "model_mismatch"


def test_contract_needs_no_model_load(monkeypatch: pytest.MonkeyPatch) -> None:
    # With the embedding library impossible to import, the contract of the
    # configured model can still be made and compared.
    for name in ("fastembed", "onnxruntime", "tokenizers", "numpy"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in ("models", "contract"):
        monkeypatch.delitem(sys.modules, f"collective.lancedb.embedding.{name}")
    models = importlib.import_module("collective.lancedb.embedding.models")
    contract = importlib.import_module("collective.lancedb.embedding.contract")
    made = contract.contract_of(models.spec_of(models.DEFAULT_MODEL))
    assert dataclasses.astuple(made) == dataclasses.astuple(CURRENT)
    assert contract.check(None, made) == "chunks_not_built"
