"""The embedding models this package knows how to use.

A model is described by what the provider needs to load it and what the
contract records about it. Nothing here loads a model.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


class UnknownModel(ValueError):
    """No description of the model with this id is available."""


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    dimension: int
    #: The most tokens the model takes, prefix and special tokens included.
    #: None for a model that the embedding library lists itself: its limit
    #: is known only once the model is loaded, and nothing may be chunked
    #: or embedded on a guess.
    max_tokens: int | None
    #: Put before the text by the provider, by the role of the text.
    query_prefix: str
    passage_prefix: str
    pooling: str
    #: Where the provider registers the model from; None for a model that
    #: the embedding library lists itself.
    hf_repo: str | None
    model_file: str | None


DEFAULT_MODEL = "intfloat/multilingual-e5-small"

#: Only the default: every model registered here can clash with the
#: registration of another add-on in the same process.
MODELS: Mapping[str, ModelSpec] = MappingProxyType(
    {
        DEFAULT_MODEL: ModelSpec(
            model_id=DEFAULT_MODEL,
            dimension=384,
            max_tokens=512,
            # E5 models are trained with these prefixes, trailing space
            # included; without them the vectors are worse.
            query_prefix="query: ",
            passage_prefix="passage: ",
            pooling="mean",
            hf_repo="intfloat/multilingual-e5-small",
            # The full-precision file: the quantized ones depend on the
            # instruction set of the CPU.
            model_file="onnx/model.onnx",
        )
    }
)


def spec_of(model_id: str) -> ModelSpec:
    """The description of a model; the id is compared exactly."""
    try:
        return MODELS[model_id]
    except KeyError:
        raise UnknownModel(f"unknown embedding model {model_id!r}") from None
