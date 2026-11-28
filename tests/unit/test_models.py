from __future__ import annotations

import dataclasses

import pytest

from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import MODELS
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.models import spec_of


def test_default_model_spec() -> None:
    assert DEFAULT_MODEL == "intfloat/multilingual-e5-small"
    assert spec_of(DEFAULT_MODEL) == ModelSpec(
        model_id="intfloat/multilingual-e5-small",
        dimension=384,
        max_tokens=512,
        query_prefix="query: ",
        passage_prefix="passage: ",
        pooling="mean",
        hf_repo="intfloat/multilingual-e5-small",
        model_file="onnx/model.onnx",
    )


def test_only_the_default_model_is_registered() -> None:
    # Every registered model can clash with another add-on's registration.
    assert list(MODELS) == [DEFAULT_MODEL]
    assert all(spec.model_id == model_id for model_id, spec in MODELS.items())
    with pytest.raises(TypeError):
        MODELS["other"] = MODELS[DEFAULT_MODEL]  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        MODELS[DEFAULT_MODEL].dimension = 768  # type: ignore[misc]


@pytest.mark.parametrize(
    "model_id",
    ["", "no/such-model", "INTFLOAT/MULTILINGUAL-E5-SMALL", " " + DEFAULT_MODEL],
)
def test_unknown_model_is_rejected(model_id: str) -> None:
    with pytest.raises(UnknownModel) as caught:
        spec_of(model_id)
    assert repr(model_id) in str(caught.value)


def test_e5_prefixes_end_with_space() -> None:
    spec = spec_of(DEFAULT_MODEL)
    assert spec.query_prefix == "query: "
    assert spec.passage_prefix == "passage: "
    assert spec.query_prefix != spec.passage_prefix
