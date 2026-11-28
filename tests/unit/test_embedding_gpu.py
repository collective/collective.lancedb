"""The GPU is asked for by the cache build only, and only a session that
really runs on it is accepted."""

from __future__ import annotations

import io
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.embedding import provider as provider_module
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.embedding.provider import FastEmbedProvider
from collective.lancedb.embedding.provider import session_providers

SPEC = ModelSpec(
    model_id="stand-in/model",
    dimension=4,
    max_tokens=16,
    query_prefix="",
    passage_prefix="",
    pooling="mean",
    hf_repo=None,
    model_file=None,
)


class Tokenizer:
    def __init__(self) -> None:
        self.truncation = {"max_length": 16}

    def to_str(self) -> str:
        return ""

    @classmethod
    def from_str(cls, text: str) -> Tokenizer:
        return cls()

    def no_truncation(self) -> None:
        pass

    def no_padding(self) -> None:
        pass


class Session:
    def __init__(self, providers: list[str]) -> None:
        self._providers = providers

    def get_providers(self) -> list[str]:
        return self._providers


class Library:
    """A stand-in for the embedding library: records what was asked, and
    gives a session on ``gets`` (None: a session that cannot be read)."""

    def __init__(self, gets: list[str] | None, refuses: bool = False) -> None:
        self.asked: list[list[str]] = []
        self.gets = gets
        self.refuses = refuses
        library = self

        class TextEmbedding:
            def __init__(self, **kwargs: Any) -> None:
                library.asked.append(list(kwargs["providers"]))
                if library.refuses:
                    raise ValueError("Provider CUDAExecutionProvider is not available")
                inner = types.SimpleNamespace(tokenizer=Tokenizer())
                if library.gets is not None:
                    inner.model = Session(library.gets)
                self.model = inner

        self.module = types.ModuleType("fastembed")
        self.module.TextEmbedding = TextEmbedding  # type: ignore[attr-defined]


@pytest.fixture
def library(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(gets: list[str] | None, refuses: bool = False) -> Library:
        made = Library(gets, refuses)
        monkeypatch.setitem(sys.modules, "fastembed", made.module)
        monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))
        monkeypatch.setattr(provider_module, "_engines", {})
        return made

    return install


def test_the_cpu_is_named_and_recorded(library: Any) -> None:
    made = library(["CPUExecutionProvider"])
    engine = FastEmbedProvider(SPEC, threads=1, allow_download=False)
    engine.preload()
    assert made.asked == [["CPUExecutionProvider"]]
    assert engine.execution() == "CPUExecutionProvider"


def test_the_gpu_when_the_session_runs_on_it(library: Any) -> None:
    made = library(["CUDAExecutionProvider", "CPUExecutionProvider"])
    engine = FastEmbedProvider(SPEC, threads=1, allow_download=False, gpu=True)
    engine.preload()
    assert made.asked == [["CUDAExecutionProvider"]]
    assert engine.execution() == "CUDAExecutionProvider"


@pytest.mark.parametrize(
    ("gets", "refuses"),
    [
        (["CPUExecutionProvider"], False),
        (None, False),
        (None, True),
    ],
    ids=["fell-back-to-cpu", "session-unknown", "no-gpu-build"],
)
def test_a_gpu_that_was_not_got_stops_the_load(
    library: Any, gets: list[str] | None, refuses: bool
) -> None:
    library(gets, refuses)
    engine = FastEmbedProvider(SPEC, threads=1, allow_download=False, gpu=True)
    with pytest.raises(EmbeddingUnavailable):
        engine.preload()
    assert engine.state() == "failed"


def test_the_site_s_provider_runs_on_the_cpu_whatever_the_environment(
    library: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = library(["CPUExecutionProvider"])
    monkeypatch.setattr(provider_module, "_providers", {})
    monkeypatch.setattr(provider_module, "resolve_spec", lambda model_id: SPEC)
    for name, value in {
        "COLLECTIVE_LANCEDB_EMBEDDING_THREADS": "1",
        "COLLECTIVE_LANCEDB_EMBEDDING_PROVIDER": "cuda",
        "CUDA_VISIBLE_DEVICES": "0",
    }.items():
        monkeypatch.setenv(name, value)
    engine = provider_module.shared_provider(SPEC.model_id, allow_download=False)
    engine.preload()
    assert made.asked == [["CPUExecutionProvider"]]


def test_session_providers_reads_only_a_list_of_names() -> None:
    model = types.SimpleNamespace(
        model=types.SimpleNamespace(model=Session(["A", "B"]))
    )
    assert session_providers(model) == ["A", "B"]
    assert session_providers(object()) is None
    broken = types.SimpleNamespace(
        model=types.SimpleNamespace(
            model=types.SimpleNamespace(get_providers=lambda: 3)
        )
    )
    assert session_providers(broken) is None


def test_the_build_command_passes_the_gpu_choice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from collective.lancedb.vector import cache_tools

    seen: list[bool] = []

    class Loaded:
        def __init__(
            self, spec: Any, *, threads: int, allow_download: bool, gpu: bool = False
        ) -> None:
            seen.append(gpu)

        def preload(self) -> None:
            raise EmbeddingUnavailable("embedding_unavailable", "no GPU here")

    monkeypatch.setattr(provider_module, "FastEmbedProvider", Loaded)
    monkeypatch.setattr(provider_module, "fastembed_available", lambda: True)
    monkeypatch.setattr(provider_module, "resolve_spec", lambda model_id: SPEC)
    copy = tmp_path / "copy"
    copy.mkdir()
    environ = {"FASTEMBED_CACHE_PATH": "x", "COLLECTIVE_LANCEDB_EMBEDDING_THREADS": "1"}
    out = io.StringIO()
    args = ["build", str(copy), str(tmp_path / "out")]
    assert (
        cache_tools.main([*args, "--provider", "cuda"], environ=environ, out=out) == 1
    )
    assert cache_tools.main(args, environ=environ, out=out) == 1
    assert seen == [True, False]
    assert "no GPU here" in out.getvalue()
    assert (
        cache_tools.main([*args, "--provider", "rocm"], environ=environ, out=out) == 2
    )
