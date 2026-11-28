from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import MODELS
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import resolve_spec

CATALOG: list[dict[str, Any]] = [
    {"model": "BAAI/bge-small-en-v1.5", "dim": 384, "description": "English"},
    {"model": "sentence-transformers/all-MiniLM-L6-v2", "dim": 384},
    {"model": "broken entry without dim"},
    {"dim": 3},
    {"model": "wrong/dim-type", "dim": "384"},
]


def install_library(monkeypatch: pytest.MonkeyPatch, catalog: Any) -> list[int]:
    """Put a stand-in for the embedding library into ``sys.modules``."""
    calls: list[int] = []

    class TextEmbedding:
        @classmethod
        def list_supported_models(cls) -> Any:
            calls.append(1)
            return catalog

    module = types.ModuleType("fastembed")
    module.TextEmbedding = TextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", module)
    return calls


def remove_library(monkeypatch: pytest.MonkeyPatch) -> None:
    # None in sys.modules makes the import fail, as when the extra is absent.
    monkeypatch.setitem(sys.modules, "fastembed", None)


def test_registered_model_needs_no_library(monkeypatch: pytest.MonkeyPatch) -> None:
    remove_library(monkeypatch)
    assert resolve_spec(DEFAULT_MODEL) is MODELS[DEFAULT_MODEL]


def test_registered_model_does_not_ask_the_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_library(monkeypatch, CATALOG)
    assert resolve_spec(DEFAULT_MODEL) is MODELS[DEFAULT_MODEL]
    assert calls == []


def test_resolve_spec_finds_catalog_model_without_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_library(monkeypatch, CATALOG)
    spec = resolve_spec("BAAI/bge-small-en-v1.5")
    assert spec.model_id == "BAAI/bge-small-en-v1.5"
    assert spec.dimension == 384
    assert spec.query_prefix == ""
    assert spec.passage_prefix == ""
    # Not registered by this package: the library knows where the files are.
    assert spec.hf_repo is None
    assert spec.model_file is None


def test_catalog_model_spec_has_no_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The catalog does not state the token limit. No stand-in value: a
    # limit that is too high would let chunks lose their end unnoticed.
    install_library(monkeypatch, CATALOG)
    for model_id in (
        "BAAI/bge-small-en-v1.5",
        "sentence-transformers/all-MiniLM-L6-v2",
    ):
        spec = resolve_spec(model_id)
        assert spec.max_tokens is None
        assert spec.pooling == "catalog"
    assert resolve_spec(DEFAULT_MODEL).max_tokens == 512
    assert resolve_spec(DEFAULT_MODEL).pooling == "mean"


def test_resolve_spec_rejects_differently_cased_id_with_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same model under two spellings would be two models in the
    # contract, so only the listed spelling is taken.
    install_library(monkeypatch, CATALOG)
    with pytest.raises(UnknownModel) as caught:
        resolve_spec("baai/BGE-small-en-v1.5")
    assert "'BAAI/bge-small-en-v1.5'" in str(caught.value)
    with pytest.raises(UnknownModel) as caught:
        resolve_spec(DEFAULT_MODEL.upper())
    assert repr(DEFAULT_MODEL) in str(caught.value)


def test_differently_cased_registered_id_gets_hint_without_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remove_library(monkeypatch)
    with pytest.raises(UnknownModel) as caught:
        resolve_spec("Intfloat/Multilingual-E5-Small")
    assert repr(DEFAULT_MODEL) in str(caught.value)


@pytest.mark.parametrize("model_id", ["", "no/such-model", " BAAI/bge-small-en-v1.5"])
def test_model_in_neither_list_is_unknown(
    monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    install_library(monkeypatch, CATALOG)
    with pytest.raises(UnknownModel) as caught:
        resolve_spec(model_id)
    assert repr(model_id) in str(caught.value)


def test_catalog_model_is_unknown_without_the_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the extra the catalog cannot be read: only registered ids pass.
    remove_library(monkeypatch)
    with pytest.raises(UnknownModel) as caught:
        resolve_spec("BAAI/bge-small-en-v1.5")
    assert "'BAAI/bge-small-en-v1.5'" in str(caught.value)


@pytest.mark.parametrize(
    "model_id", ["broken entry without dim", "wrong/dim-type", "None"]
)
def test_unusable_catalog_entries_are_not_models(
    monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    install_library(monkeypatch, CATALOG)
    with pytest.raises(UnknownModel):
        resolve_spec(model_id)


def test_library_without_a_catalog_knows_no_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "fastembed", types.ModuleType("fastembed"))
    with pytest.raises(UnknownModel):
        resolve_spec("BAAI/bge-small-en-v1.5")
    assert resolve_spec(DEFAULT_MODEL) is MODELS[DEFAULT_MODEL]
