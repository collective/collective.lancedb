"""The package without the embedding library (no extra ``[vector]``).

The library is made impossible to import, whatever is installed, so these
tests run, and mean the same, in every environment.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from collective.lancedb.embedding import provider as provider_module
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import MODELS
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.embedding.provider import FastEmbedProvider
from collective.lancedb.embedding.provider import fastembed_available
from collective.lancedb.embedding.provider import resolve_spec

LIBRARY = ("fastembed", "onnxruntime", "tokenizers")


@pytest.fixture(autouse=True)
def no_library(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name.split(".")[0] in LIBRARY:
            monkeypatch.delitem(sys.modules, name)
    for name in LIBRARY:
        # None makes "import name" raise ImportError.
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(provider_module, "_available", None)
    monkeypatch.setattr(provider_module, "_engines", {})
    monkeypatch.setattr(provider_module, "_providers", {})


def test_package_imports_without_fastembed(monkeypatch: pytest.MonkeyPatch) -> None:
    names = [
        "collective.lancedb.embedding.interfaces",
        "collective.lancedb.embedding.models",
        "collective.lancedb.embedding.provider",
        "collective.lancedb.embedding.contract",
        "collective.lancedb.vector.chunker",
        "collective.lancedb.vector.hybrid",
        "collective.lancedb.vector.service",
    ]
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    for name in names:
        importlib.import_module(name)
    assert all(sys.modules.get(name) is None for name in LIBRARY)


def test_fastembed_available_is_false() -> None:
    assert fastembed_available() is False
    # Found out once per process: not asked again when it could be imported.
    sys.modules["fastembed"] = types.ModuleType("fastembed")
    assert fastembed_available() is False


def test_model_setting_accepts_only_known_ids_without_fastembed() -> None:
    assert resolve_spec(DEFAULT_MODEL) is MODELS[DEFAULT_MODEL]
    with pytest.raises(UnknownModel):
        resolve_spec("BAAI/bge-small-en-v1.5")


def test_loading_reports_vector_not_installed() -> None:
    provider = FastEmbedProvider(MODELS[DEFAULT_MODEL], threads=1, allow_download=False)
    assert provider.state() == "not_loaded"
    for call in (
        provider.preload,
        lambda: provider.embed_query("text"),
        lambda: provider.embed_passages(["text"]),
        provider.passage_budget,
        lambda: provider.count("text"),
        lambda: provider.max_tokens,
    ):
        with pytest.raises(EmbeddingUnavailable) as caught:
            call()
        assert caught.value.reason == "vector_not_installed"
    assert provider.state() == "failed"
