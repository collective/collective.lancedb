"""How the provider uses the embedding library.

These tests need the library (the extra ``[vector]``) but never a model:
the class that would load one is replaced by a stand-in that records how
it was called and carries a small real tokenizer.
"""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

fastembed = pytest.importorskip("fastembed")

from fastembed.common.model_description import ModelSource  # noqa: E402
from fastembed.common.model_description import PoolingType  # noqa: E402
from fastembed.text.custom_text_embedding import CustomTextEmbedding  # noqa: E402
from tokenizers import Tokenizer  # noqa: E402
from tokenizers.models import WordLevel  # noqa: E402
from tokenizers.pre_tokenizers import Whitespace  # noqa: E402
from tokenizers.processors import TemplateProcessing  # noqa: E402

from collective.lancedb.embedding import provider as provider_module  # noqa: E402
from collective.lancedb.embedding.models import DEFAULT_MODEL  # noqa: E402
from collective.lancedb.embedding.models import MODELS  # noqa: E402
from collective.lancedb.embedding.models import UnknownModel  # noqa: E402
from collective.lancedb.embedding.provider import BATCH_SIZE  # noqa: E402
from collective.lancedb.embedding.provider import LOCAL_LOAD_RETRY_SECONDS  # noqa: E402
from collective.lancedb.embedding.provider import PRELOAD_RETRY_SECONDS  # noqa: E402
from collective.lancedb.embedding.provider import THREADS_ENV  # noqa: E402
from collective.lancedb.embedding.provider import EmbeddingDimensionMismatch  # noqa: E402
from collective.lancedb.embedding.provider import EmbeddingInputTooLong  # noqa: E402
from collective.lancedb.embedding.provider import EmbeddingUnavailable  # noqa: E402
from collective.lancedb.embedding.provider import FastEmbedProvider  # noqa: E402
from collective.lancedb.embedding.provider import fastembed_available  # noqa: E402
from collective.lancedb.embedding.provider import resolve_spec  # noqa: E402
from collective.lancedb.embedding.provider import shared_provider  # noqa: E402
from collective.lancedb.vector.chunker import split  # noqa: E402

pytestmark = pytest.mark.vector

E5 = MODELS[DEFAULT_MODEL]
#: A model the library lists itself.
CATALOG_ID = "BAAI/bge-small-en-v1.5"
WORDS = ["query", "passage", ":", "a", "b", "c", "."]


def make_tokenizer(limit: int | None) -> Tokenizer:
    """A whitespace tokenizer that adds [CLS] and [SEP] and cuts at ``limit``."""
    vocabulary = {"[UNK]": 0, "[CLS]": 1, "[SEP]": 2}
    vocabulary.update({word: number for number, word in enumerate(WORDS, 3)})
    tokenizer = Tokenizer(WordLevel(vocabulary, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer.post_processor = TemplateProcessing(
        single="[CLS] $A [SEP]", special_tokens=[("[CLS]", 1), ("[SEP]", 2)]
    )
    if limit is not None:
        tokenizer.enable_truncation(max_length=limit)
    return tokenizer


class Library:
    """What the stand-in class was asked to do."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.embedded: list[list[str]] = []
        self.limit: int | None = 512
        self.dimension = 384
        self.error: Exception | None = None
        self.gate: threading.Event | None = None
        self.model_dir = Path("/cache/models--x--y/snapshots/0123abcd")
        #: text -> vector; other texts get a vector made from their length.
        self.vectors: dict[str, list[float]] = {}


@pytest.fixture
def library(monkeypatch: pytest.MonkeyPatch) -> Iterator[Library]:
    state = Library()

    class StandIn(fastembed.TextEmbedding):  # type: ignore[misc]
        def __init__(self, **kwargs: Any) -> None:
            state.created.append(kwargs)
            if state.gate is not None:
                state.gate.wait(10)
            if state.error is not None:
                raise state.error
            self.model = SimpleNamespace(
                tokenizer=make_tokenizer(state.limit), _model_dir=state.model_dir
            )

        def embed(self, documents: Any, batch_size: int = 256, **kwargs: Any) -> Any:
            texts = list(documents)
            state.embedded.append(texts)
            for text in texts:
                yield state.vectors.get(
                    text, [float(len(text)), 1.0] + [0.0] * (state.dimension - 2)
                )

    monkeypatch.setattr(fastembed, "TextEmbedding", StandIn)
    # The registration and the engines are per process: put them back.
    models = list(CustomTextEmbedding.SUPPORTED_MODELS)
    mapping = dict(CustomTextEmbedding.POSTPROCESSING_MAPPING)
    monkeypatch.setattr(provider_module, "_engines", {})
    monkeypatch.setattr(provider_module, "_providers", {})
    yield state
    CustomTextEmbedding.SUPPORTED_MODELS[:] = models
    CustomTextEmbedding.POSTPROCESSING_MAPPING.clear()
    CustomTextEmbedding.POSTPROCESSING_MAPPING.update(mapping)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(provider_module, "_now", lambda: now[0])
    return now


def provider(spec: Any = E5, *, download: bool = False) -> FastEmbedProvider:
    return FastEmbedProvider(spec, threads=2, allow_download=download)


def registered(model_id: str) -> list[dict[str, Any]]:
    return [
        entry
        for entry in fastembed.TextEmbedding.list_supported_models()
        if entry["model"].lower() == model_id.lower()
    ]


# -- the catalog of the library ------------------------------------------------


def test_library_is_available() -> None:
    assert fastembed_available() is True


def test_catalog_entries_have_model_and_dim() -> None:
    entries = fastembed.TextEmbedding.list_supported_models()
    assert entries
    for entry in entries:
        assert isinstance(entry["model"], str) and entry["model"]
        assert type(entry["dim"]) is int and entry["dim"] > 0
    names = {entry["model"] for entry in entries}
    assert CATALOG_ID in names
    # The default model is not listed: this package registers it.
    assert DEFAULT_MODEL.lower() not in {name.lower() for name in names}


def test_catalog_model_spec_has_no_max_tokens() -> None:
    spec = resolve_spec(CATALOG_ID)
    assert spec.max_tokens is None
    assert spec.pooling == "catalog"


def test_resolve_spec_finds_catalog_model_without_prefix() -> None:
    spec = resolve_spec(CATALOG_ID)
    assert (spec.model_id, spec.dimension) == (CATALOG_ID, 384)
    assert (spec.query_prefix, spec.passage_prefix) == ("", "")
    assert (spec.hf_repo, spec.model_file) == (None, None)
    assert resolve_spec(DEFAULT_MODEL) is E5


def test_resolve_spec_rejects_differently_cased_id_with_hint() -> None:
    with pytest.raises(UnknownModel) as caught:
        resolve_spec(CATALOG_ID.lower())
    assert repr(CATALOG_ID) in str(caught.value)
    with pytest.raises(UnknownModel):
        resolve_spec("no/such-model")


# -- loading ---------------------------------------------------------------------


def test_making_a_provider_loads_nothing(library: Library) -> None:
    made = provider()
    assert made.state() == "not_loaded"
    assert made.revision() is None
    assert (made.model_id, made.dimension) == (DEFAULT_MODEL, 384)
    assert library.created == []
    assert registered(DEFAULT_MODEL) == []
    for threads in (0, -1, True, 2.0):
        with pytest.raises(ValueError):
            FastEmbedProvider(E5, threads=threads, allow_download=False)  # type: ignore[arg-type]


def test_cpu_provider_is_explicit(library: Library) -> None:
    provider().preload()
    (call,) = library.created
    assert call["providers"] == ["CPUExecutionProvider"]
    assert call["model_name"] == DEFAULT_MODEL
    assert call["threads"] == 2
    assert "cuda" not in call and "device_ids" not in call


def test_cache_dir_is_not_passed(library: Library) -> None:
    provider().preload()
    provider(resolve_spec(CATALOG_ID)).preload()
    assert len(library.created) == 2
    for call in library.created:
        # The library reads its own environment variable only when no
        # directory is given.
        assert "cache_dir" not in call
        assert "specific_model_path" not in call


def test_search_path_does_not_download(
    library: Library, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider(download=False).preload()
    assert library.created[-1]["local_files_only"] is True
    provider(resolve_spec(CATALOG_ID), download=True).preload()
    assert library.created[-1]["local_files_only"] is False

    # With the real class and an empty cache: no files, no download, a
    # reason instead.
    monkeypatch.undo()
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
    monkeypatch.setattr(provider_module, "_engines", {})
    real = provider(download=False)
    with pytest.raises(EmbeddingUnavailable) as caught:
        real.preload()
    assert caught.value.reason == "embedding_unavailable"
    assert real.state() == "failed"
    assert real.failure()
    assert list(tmp_path.rglob("*.onnx")) == []


def test_loaded_state_and_revision(library: Library) -> None:
    made = provider()
    made.preload()
    assert made.state() == "loaded"
    assert made.failure() == ""
    assert made.revision() == "0123abcd"
    made.preload()
    assert len(library.created) == 1
    library.model_dir = Path("/somewhere/else")
    other = provider(resolve_spec(CATALOG_ID))
    other.preload()
    assert other.revision() is None
    # Wherever below the snapshot the files are.
    library.model_dir = Path("/cache/models--x--y/snapshots/4567cdef/onnx")
    deeper = FastEmbedProvider(E5, threads=5, allow_download=False)
    deeper.preload()
    assert deeper.revision() == "4567cdef"


def test_custom_model_registered_once(library: Library) -> None:
    first = provider(download=False)
    second = provider(download=True)
    first.preload()
    second.preload()
    FastEmbedProvider(E5, threads=4, allow_download=False).preload()
    (entry,) = registered(DEFAULT_MODEL)
    assert entry["model"] == DEFAULT_MODEL
    assert entry["dim"] == 384
    assert entry["model_file"] == "onnx/model.onnx"
    assert entry["sources"]["hf"] == "intfloat/multilingual-e5-small"
    config = CustomTextEmbedding.POSTPROCESSING_MAPPING[DEFAULT_MODEL]
    assert config.pooling is PoolingType.MEAN
    # Normalization is this package's own step.
    assert config.normalization is False
    # A model of the catalog is not registered again.
    provider(resolve_spec(CATALOG_ID)).preload()
    assert len(registered(CATALOG_ID)) == 1


def test_one_engine_for_both_ways_of_loading(library: Library) -> None:
    local = provider(download=False)
    worker = provider(download=True)
    worker.preload()
    assert local.state() == "loaded"
    local.embed_query("a")
    # Other threads: another engine.
    assert FastEmbedProvider(E5, threads=4, allow_download=False).state() == (
        "not_loaded"
    )
    assert len(library.created) == 1


def register(model: str, *, dim: int = 384, pooling: Any = PoolingType.MEAN) -> None:
    fastembed.TextEmbedding.add_custom_model(
        model=model,
        pooling=pooling,
        normalization=True,
        sources=ModelSource(hf="intfloat/multilingual-e5-small"),
        dim=dim,
        model_file="onnx/model.onnx",
    )


def test_registration_compare_is_case_insensitive(library: Library) -> None:
    # Another add-on registered the same model under another spelling; a
    # second registration would be refused by the library.
    register(DEFAULT_MODEL.upper())
    made = provider()
    made.preload()
    assert made.state() == "loaded"
    assert len(registered(DEFAULT_MODEL)) == 1


@pytest.mark.parametrize(
    "other",
    [
        {"dim": 768},
        {"pooling": PoolingType.CLS},
    ],
)
def test_conflicting_registration_is_unavailable(
    library: Library, other: dict[str, Any]
) -> None:
    register(DEFAULT_MODEL, **other)
    made = provider()
    with pytest.raises(EmbeddingUnavailable) as caught:
        made.preload()
    assert caught.value.reason == "embedding_unavailable"
    assert "registered" in caught.value.detail
    assert made.state() == "failed"
    # Nothing was loaded with the other add-on's settings.
    assert library.created == []


def test_conflicting_source_or_file_is_unavailable(library: Library) -> None:
    fastembed.TextEmbedding.add_custom_model(
        model=DEFAULT_MODEL,
        pooling=PoolingType.MEAN,
        normalization=False,
        sources=ModelSource(hf="someone/else"),
        dim=384,
        model_file="onnx/model.onnx",
    )
    with pytest.raises(EmbeddingUnavailable):
        provider().preload()
    CustomTextEmbedding.SUPPORTED_MODELS.clear()
    CustomTextEmbedding.POSTPROCESSING_MAPPING.clear()
    fastembed.TextEmbedding.add_custom_model(
        model=DEFAULT_MODEL,
        pooling=PoolingType.MEAN,
        normalization=False,
        sources=ModelSource(hf="intfloat/multilingual-e5-small"),
        dim=384,
        model_file="onnx/model_quantized.onnx",
    )
    with pytest.raises(EmbeddingUnavailable):
        FastEmbedProvider(E5, threads=3, allow_download=False).preload()


# -- the token limit -------------------------------------------------------------


def test_token_limit_is_read_from_tokenizer_truncation(library: Library) -> None:
    library.limit = 128
    made = provider(resolve_spec(CATALOG_ID))
    assert made.max_tokens == 128
    # [CLS] and [SEP]; no prefix for a model of the catalog.
    assert made.passage_budget() == 126
    assert made.state() == "loaded"


@pytest.mark.parametrize("limit", [None, 0])
def test_missing_truncation_is_embedding_unavailable(
    library: Library, limit: int | None
) -> None:
    library.limit = limit
    if limit == 0:
        # A limit that is not a limit.
        tokenizer = SimpleNamespace(truncation={"max_length": 0})
        assert provider_module.truncation_limit(tokenizer) is None
        library.limit = None
    made = provider(resolve_spec(CATALOG_ID))
    with pytest.raises(EmbeddingUnavailable) as caught:
        made.preload()
    assert caught.value.reason == "embedding_unavailable"
    assert "token limit" in caught.value.detail
    assert made.state() == "failed"
    assert "token limit" in made.failure()
    with pytest.raises(EmbeddingUnavailable):
        made.embed_passages(["a"])
    assert library.embedded == []


def test_known_model_with_smaller_tokenizer_limit_is_unavailable(
    library: Library,
) -> None:
    library.limit = 256
    made = provider()
    with pytest.raises(EmbeddingUnavailable) as caught:
        made.preload()
    assert "256" in caught.value.detail and "512" in caught.value.detail
    assert made.state() == "failed"


@pytest.mark.parametrize("limit", [512, 1024, None])
def test_known_model_keeps_its_registered_limit(
    library: Library, limit: int | None
) -> None:
    library.limit = limit
    assert provider().max_tokens == 512


# -- waiting after a failure -----------------------------------------------------


def test_failed_local_load_is_tried_again_after_ten_seconds(
    library: Library, clock: list[float]
) -> None:
    assert LOCAL_LOAD_RETRY_SECONDS == 10
    library.error = ValueError("no files")
    made = provider(download=False)
    with pytest.raises(EmbeddingUnavailable) as caught:
        made.embed_query("a")
    assert "ValueError" in caught.value.detail
    assert len(library.created) == 1
    # Requests in the meantime do not look for the files again.
    clock[0] += 9.9
    with pytest.raises(EmbeddingUnavailable) as again:
        made.embed_query("a")
    assert again.value.detail == caught.value.detail
    assert len(library.created) == 1
    assert made.state() == "failed"
    # The worker put the files in place.
    library.error = None
    clock[0] += 0.2
    made.embed_query("a")
    assert len(library.created) == 2
    assert made.state() == "loaded"
    assert made.failure() == ""


def test_failed_download_is_tried_again_after_sixty_seconds(
    library: Library, clock: list[float]
) -> None:
    assert PRELOAD_RETRY_SECONDS == 60
    library.error = OSError("network")
    worker = provider(download=True)
    with pytest.raises(EmbeddingUnavailable):
        worker.preload()
    clock[0] += 59
    assert worker.start_preload() is False
    with pytest.raises(EmbeddingUnavailable):
        worker.preload()
    assert len(library.created) == 1
    clock[0] += 2
    with pytest.raises(EmbeddingUnavailable):
        worker.preload()
    assert len(library.created) == 2


def test_one_way_failing_does_not_hold_back_the_other(
    library: Library, clock: list[float]
) -> None:
    library.error = ValueError("no files")
    local = provider(download=False)
    worker = provider(download=True)
    with pytest.raises(EmbeddingUnavailable):
        local.preload()
    # The worker may still try, and its success serves the search at once.
    library.error = None
    worker.preload()
    assert local.state() == "loaded"
    local.embed_query("a")
    assert len(library.created) == 2


def test_search_does_not_wait_for_a_load_in_progress(library: Library) -> None:
    library.gate = threading.Event()
    worker = provider(download=True)
    local = provider(download=False)
    assert worker.start_preload() is True
    for _ in range(1000):
        if library.created:
            break
        threading.Event().wait(0.01)
    assert worker.state() == "loading"
    assert worker.start_preload() is False
    with pytest.raises(EmbeddingUnavailable) as caught:
        local.embed_query("a")
    assert "being loaded" in caught.value.detail
    # Not a failure of its own: it is tried again without waiting.
    assert local.state() == "loading"
    library.gate.set()
    for _ in range(1000):
        if worker.state() == "loaded":
            break
        threading.Event().wait(0.01)
    assert local.state() == "loaded"
    local.embed_query("a")
    assert len(library.created) == 1


def test_background_preload_keeps_the_failure(library: Library) -> None:
    library.error = OSError("network")
    worker = provider(download=True)
    assert worker.start_preload() is True
    for _ in range(1000):
        if worker.state() == "failed":
            break
        threading.Event().wait(0.01)
    assert worker.state() == "failed"
    assert "OSError" in worker.failure()


# -- tokens and vectors ----------------------------------------------------------


def test_budget_and_count_include_the_prefix(library: Library) -> None:
    library.limit = 512
    made = provider()
    # "passage: " is two tokens here, with [CLS] and [SEP] four.
    assert made.passage_budget() == 508
    assert made.count("a b c") == 3
    assert made.count("") == 0
    assert made.offsets("a  b c.") == [(0, 1), (3, 4), (5, 6), (6, 7)]
    # Counting does not cut, whatever the model's tokenizer does.
    assert made.count(" ".join(["a"] * 600)) == 600


def test_chunker_fills_the_real_budget(library: Library) -> None:
    made = provider()
    text = " ".join(["a b c ."] * 400)
    chunks, truncated = split(text, made)
    assert not truncated
    assert [chunk.token_count for chunk in chunks] == [508, 508, 508, 76]
    vectors = made.embed_passages(
        [text[chunk.source_start : chunk.source_end] for chunk in chunks]
    )
    assert len(vectors) == 4


def test_passages_and_queries_get_their_prefix(library: Library) -> None:
    made = provider()
    made.embed_passages(["a b", "c"])
    made.embed_query("a b")
    assert library.embedded == [["passage: a b", "passage: c"], ["query: a b"]]
    plain = provider(resolve_spec(CATALOG_ID))
    plain.embed_passages(["a b"])
    plain.embed_query("a b")
    assert library.embedded[2:] == [["a b"], ["a b"]]


def test_vectors_are_normalized_here(library: Library) -> None:
    library.vectors["passage: a"] = [3.0, 4.0] + [0.0] * 382
    (vector,) = provider().embed_passages(["a"])
    assert list(vector[:3]) == pytest.approx([0.6, 0.8, 0.0])
    assert type(vector) is list


def test_wrong_dimension_is_refused(library: Library) -> None:
    library.dimension = 383
    with pytest.raises(EmbeddingDimensionMismatch):
        provider().embed_passages(["a"])


def test_text_over_the_limit_is_refused_not_cut(library: Library) -> None:
    library.limit = 512
    made = provider()
    fits = " ".join(["a"] * 508)
    made.embed_passages([fits])
    with pytest.raises(EmbeddingInputTooLong):
        made.embed_passages(["b", fits + " a"])
    # Nothing of the refused call reached the model.
    assert library.embedded == [[f"passage: {fits}"]]


def test_a_query_over_the_limit_goes_to_the_model_whole(library: Library) -> None:
    # The model's tokenizer cuts a query and embeds its beginning.
    library.limit = 512
    made = provider()
    long = " ".join(["a"] * 600)
    made.embed_query(long)
    assert library.embedded == [[f"query: {long}"]]


def test_calls_to_the_model_have_at_most_32_texts(library: Library) -> None:
    assert BATCH_SIZE == 32
    made = provider()
    vectors = made.embed_passages(["a"] * 70)
    assert [len(batch) for batch in library.embedded] == [32, 32, 6]
    assert len(vectors) == 70


# -- the provider of the process ---------------------------------------------------


def test_shared_provider_is_one_per_model_and_way(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(THREADS_ENV, "3")
    local = shared_provider(DEFAULT_MODEL, allow_download=False)
    assert shared_provider(DEFAULT_MODEL, allow_download=False) is local
    worker = shared_provider(DEFAULT_MODEL, allow_download=True)
    assert worker is not local
    worker.preload()
    assert library.created[0]["threads"] == 3
    assert local.state() == "loaded"
    with pytest.raises(UnknownModel):
        shared_provider("no/such-model", allow_download=False)


def test_shared_provider_needs_the_threads(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(THREADS_ENV, raising=False)
    with pytest.raises(EmbeddingUnavailable) as caught:
        shared_provider(DEFAULT_MODEL, allow_download=False)
    assert caught.value.reason == "embedding_unavailable"
    assert THREADS_ENV in caught.value.detail
    assert library.created == []


def test_spec_fields_used_for_loading_exist() -> None:
    names = {field.name for field in dataclasses.fields(E5)}
    assert {"hf_repo", "model_file", "pooling", "max_tokens"} <= names


def _wait(condition: Any) -> None:
    for _ in range(1000):
        if condition():
            return
        threading.Event().wait(0.01)
    raise AssertionError("not reached")


def test_a_reader_preload_first_the_search_does_not_wait(library: Library) -> None:
    # A reader preloads without downloading; a search that comes while it
    # loads is told the model is being loaded, at once.
    library.gate = threading.Event()
    preload = provider(download=False)
    search = provider(download=False)
    assert preload.start_preload() is True
    _wait(lambda: library.created)
    with pytest.raises(EmbeddingUnavailable) as caught:
        search.embed_query("a")
    assert "being loaded" in caught.value.detail
    library.gate.set()
    _wait(lambda: search.state() == "loaded")
    search.embed_query("a")
    assert len(library.created) == 1
    assert all(call.get("local_files_only") for call in library.created)


def test_a_search_first_loads_the_model_and_the_preload_starts_none(
    library: Library,
) -> None:
    # The search took the model's lock before the preload: it loads in its
    # request, as without a preload, and the preload adds no second load.
    library.gate = threading.Event()
    search = provider(download=False)
    preload = provider(download=False)
    answered: list[Any] = []
    thread = threading.Thread(target=lambda: answered.append(search.embed_query("a")))
    thread.start()
    _wait(lambda: library.created)
    assert preload.start_preload() is False
    library.gate.set()
    thread.join(10)
    assert answered and preload.state() == "loaded"
    assert len(library.created) == 1
