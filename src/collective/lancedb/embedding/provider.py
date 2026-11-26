"""The embedding provider.

- the description of a model, registered here or listed by the library;
- the number of threads for embedding, read from the environment;
- the checks and the normalization applied to every vector a model returns;
- ``FastEmbedProvider``, which loads a model and embeds with it.

The provider normalizes vectors itself (L2) instead of relying on how the
model happens to be registered, so the stored vectors and the recorded
contract do not depend on other add-ons in the same process.

This is the only module that may import the embedding library, and only
inside functions: importing this module must work without it.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import threading
import time
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

from collective.lancedb import reasons
from collective.lancedb.config import ConfigurationError
from collective.lancedb.embedding.interfaces import Vector
from collective.lancedb.embedding.models import MODELS
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.models import spec_of

#: Threads used for embedding on this host. There is no default: the right
#: number depends on the host, and without it nothing is embedded.
THREADS_ENV = "COLLECTIVE_LANCEDB_EMBEDDING_THREADS"

#: The normalization named in the embedding contract.
NORMALIZATION = "l2"

#: The library pools a listed model as its catalog says.
CATALOG_POOLING = "catalog"

_THREADS_RE = re.compile(r"[0-9]+")


class EmbeddingDimensionMismatch(RuntimeError):
    """A vector does not have the dimension of its model."""


class EmbeddingInputTooLong(RuntimeError):
    """A passage has more tokens than the model takes.

    The model would drop the end of the passage without saying so.
    """


class EmbeddingNotNormalizable(RuntimeError):
    """A vector has no direction: zero length, or a value that is not finite."""


def resolve_spec(model_id: str) -> ModelSpec:
    """The description of a registered model or of one the library lists.

    Ids are compared exactly. The library itself compares them without
    case, but the same model under two spellings would be two models in
    the embedding contract; an id that differs only in case is refused,
    and the message names the listed spelling.

    Without the embedding library only registered models are known.
    """
    try:
        return spec_of(model_id)
    except UnknownModel:
        pass
    catalog = _catalog_dimensions()
    dimension = catalog.get(model_id)
    if dimension is not None:
        return ModelSpec(
            model_id=model_id,
            dimension=dimension,
            # Not in the catalog: read from the tokenizer when the model is
            # loaded. No stand-in value, which could be too high.
            max_tokens=None,
            query_prefix="",
            passage_prefix="",
            pooling=CATALOG_POOLING,
            hf_repo=None,
            model_file=None,
        )
    lowered = model_id.lower()
    for known in (*MODELS, *catalog):
        if known.lower() == lowered:
            raise UnknownModel(
                f"unknown embedding model {model_id!r}: the id is spelt {known!r}"
            )
    raise UnknownModel(f"unknown embedding model {model_id!r}")


def _catalog_dimensions() -> dict[str, int]:
    """Model id -> dimension of the models the embedding library lists.

    Empty when the library is not installed. Entries that do not have the
    expected shape are left out.
    """
    try:
        from fastembed import TextEmbedding
    except ImportError:
        return {}
    dimensions: dict[str, int] = {}
    for entry in TextEmbedding.list_supported_models():
        if not isinstance(entry, Mapping):
            continue
        model_id, dimension = entry.get("model"), entry.get("dim")
        if (
            isinstance(model_id, str)
            and isinstance(dimension, int)
            and not isinstance(dimension, bool)
            and dimension > 0
        ):
            dimensions[model_id] = dimension
    return dimensions


def embedding_threads(environ: Mapping[str, str]) -> int | None:
    """Read the number of embedding threads; None when it is not set.

    A value that is not a whole number of at least 1 is a configuration
    error, so that a typing mistake stops the start-up instead of quietly
    turning vector search off.
    """
    value = environ.get(THREADS_ENV)
    if value is None or not value.strip():
        return None
    cleaned = value.strip()
    if not _THREADS_RE.fullmatch(cleaned) or int(cleaned) < 1:
        raise ConfigurationError(f"{THREADS_ENV} must be a whole number, 1 or more")
    return int(cleaned)


def l2_normalize(vector: Vector) -> list[float]:
    """Return ``vector`` scaled to length 1, as a new list."""
    values = [float(value) for value in vector]
    # hypot scales internally: no overflow for large values, no underflow
    # to zero for small ones.
    length = math.hypot(*values)
    if length == 0.0 or not math.isfinite(length):
        raise EmbeddingNotNormalizable(
            f"a vector of length {length} cannot be normalized"
        )
    return [value / length for value in values]


def finish_vector(vector: Vector, *, dimension: int) -> list[float]:
    """Check a vector that a model returned, and normalize it."""
    if len(vector) != dimension:
        raise EmbeddingDimensionMismatch(
            f"the model returned {len(vector)} values; expected {dimension}"
        )
    return l2_normalize(vector)


def check_token_count(count: int, *, limit: int) -> None:
    """Refuse a text whose token count is over the limit of the model."""
    if count > limit:
        raise EmbeddingInputTooLong(
            f"the text has {count} tokens; the model takes {limit}"
        )


# -- the provider ---------------------------------------------------------------

#: One call to the model embeds at most this many texts.
BATCH_SIZE = 32
#: After a failed load that may download, wait this long before the next
#: attempt: a model that cannot be fetched is not asked for over and over.
PRELOAD_RETRY_SECONDS = 60.0
#: After a failed load from local files only (the search path), wait this
#: long: a request does not look for missing files every time, and files
#: put in place by the worker are found soon.
LOCAL_LOAD_RETRY_SECONDS = 10.0

#: Reasons carried by ``EmbeddingUnavailable``.
VECTOR_NOT_INSTALLED = reasons.VECTOR_NOT_INSTALLED
EMBEDDING_UNAVAILABLE = reasons.EMBEDDING_UNAVAILABLE

_CPU_PROVIDERS = ["CPUExecutionProvider"]
#: Only for the cache build (``collective.lancedb.vector.cache_tools``).
CUDA_PROVIDER = "CUDAExecutionProvider"
_POOLING = {"mean": "MEAN"}


class EmbeddingUnavailable(RuntimeError):
    """Nothing can be embedded in this process now."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        #: The reason given to callers.
        self.reason = reason
        #: What exactly is wrong, for the status page and the log.
        self.detail = detail


_available: bool | None = None


def fastembed_available() -> bool:
    """Whether the embedding library can be imported.

    Found out by importing it, once per process: a package that is found
    but fails to import is not available.
    """
    global _available
    if _available is None:
        try:
            import fastembed  # noqa: F401
        except ImportError:
            _available = False
        else:
            _available = True
    return _available


def _now() -> float:
    return time.monotonic()


@dataclass
class _Engine:
    """A loaded model, shared by every provider of the same model and threads."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    model: Any = None
    #: The model's tokenizer without truncation and padding, for counting.
    counter: Any = None
    max_tokens: int = 0
    revision: str | None = None
    #: The execution provider the model's session runs on.
    execution: str | None = None
    loading: bool = False


_engines: dict[tuple[str, int, bool], _Engine] = {}
_providers: dict[tuple[str, int, bool], FastEmbedProvider] = {}
_cache_lock = threading.Lock()
#: Registering a model changes a list of the library that the whole process
#: shares.
_registration_lock = threading.Lock()


class FastEmbedProvider:
    """``EmbeddingProvider`` and ``TokenBoundaries`` on the embedding library.

    Making one loads nothing. The model is loaded by ``preload`` (the
    worker, in a background thread) or by the first call that needs it (a
    search). ``allow_download`` says whether loading may fetch the model
    files; a search never does.
    """

    def __init__(
        self,
        spec: ModelSpec,
        *,
        threads: int,
        allow_download: bool,
        gpu: bool = False,
    ) -> None:
        if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
            raise ValueError("threads must be an integer of 1 or more")
        self._spec = spec
        self._threads = threads
        self._allow_download = allow_download
        self._gpu = gpu
        with _cache_lock:
            self._engine = _engines.setdefault((spec.model_id, threads, gpu), _Engine())
        #: When this provider's last attempt to load failed, and why. Kept
        #: per provider: a failed local load does not hold back the worker's
        #: download, nor the other way round.
        self._failed_at: float | None = None
        self._reason = EMBEDDING_UNAVAILABLE
        self._failure = ""

    # -- state ------------------------------------------------------------------

    @property
    def model_id(self) -> str:
        return self._spec.model_id

    @property
    def dimension(self) -> int:
        return self._spec.dimension

    @property
    def max_tokens(self) -> int:
        return self._loaded().max_tokens

    def state(self) -> str:
        """``"loaded"``, ``"loading"``, ``"failed"`` or ``"not_loaded"``."""
        if self._engine.model is not None:
            return "loaded"
        if self._engine.loading:
            return "loading"
        return "not_loaded" if self._failed_at is None else "failed"

    def failure(self) -> str:
        """Why the last attempt to load failed; empty when it did not."""
        return "" if self._engine.model is not None else self._failure

    def revision(self) -> str | None:
        """The name of the model snapshot that was loaded, when known."""
        return self._engine.revision

    def execution(self) -> str | None:
        """The execution provider the loaded model runs on, when known."""
        return self._engine.execution

    # -- loading ----------------------------------------------------------------

    def preload(self) -> None:
        """Load the model now, in this thread.

        Raises ``EmbeddingUnavailable`` when it cannot be loaded, or when
        the last failure is too recent to try again.
        """
        self._loaded()

    def start_preload(self) -> bool:
        """Load the model in a background thread; True when one was started.

        Nothing is started when the model is loaded or loading, or when the
        last failure is too recent.
        """
        if self.state() in ("loaded", "loading") or self._must_wait():
            return False

        def run() -> None:
            # The failure is kept for state() and failure().
            with contextlib.suppress(EmbeddingUnavailable):
                self._loaded()

        threading.Thread(
            target=run, name="collective.lancedb-preload", daemon=True
        ).start()
        return True

    def _failed(self, reason: str, detail: str) -> None:
        self._failed_at, self._reason, self._failure = _now(), reason, detail

    def _must_wait(self) -> bool:
        if self._failed_at is None:
            return False
        wait = (
            PRELOAD_RETRY_SECONDS if self._allow_download else LOCAL_LOAD_RETRY_SECONDS
        )
        return _now() - self._failed_at < wait

    def _loaded(self) -> _Engine:
        engine = self._engine
        if engine.model is not None:
            return engine
        if self._must_wait():
            raise EmbeddingUnavailable(self._reason, self._failure)
        # A load that may download can take minutes. A search does not wait
        # for it; the worker's own load does.
        if not engine.lock.acquire(blocking=self._allow_download):
            raise EmbeddingUnavailable(
                EMBEDDING_UNAVAILABLE, "the model is being loaded"
            )
        try:
            # Another thread may have loaded it while this one waited.
            if engine.model is None:
                engine.loading = True
                try:
                    _load(
                        engine,
                        self._spec,
                        self._threads,
                        self._allow_download,
                        gpu=self._gpu,
                    )
                except EmbeddingUnavailable as exc:
                    self._failed(exc.reason, exc.detail)
                    raise
                except Exception as exc:
                    detail = f"the model cannot be loaded ({type(exc).__name__})"
                    self._failed(EMBEDDING_UNAVAILABLE, detail)
                    raise EmbeddingUnavailable(EMBEDDING_UNAVAILABLE, detail) from exc
                finally:
                    engine.loading = False
        finally:
            engine.lock.release()
        return engine

    # -- tokens (TokenBoundaries) -------------------------------------------------

    def _overhead(self, engine: _Engine) -> int:
        """Tokens of an empty passage: the prefix and the special tokens."""
        return len(engine.counter.encode(self._spec.passage_prefix).ids)

    def passage_budget(self) -> int:
        engine = self._loaded()
        return engine.max_tokens - self._overhead(engine)

    def count(self, text: str) -> int:
        """Tokens ``text`` adds to a passage.

        Counted on the passage as the model gets it, prefix included, so a
        text within ``passage_budget`` is a passage within the model's limit
        whatever the tokenizer does where prefix and text meet.
        """
        engine = self._loaded()
        whole = len(engine.counter.encode(self._spec.passage_prefix + text).ids)
        return whole - self._overhead(engine)

    def offsets(self, text: str) -> list[tuple[int, int]]:
        engine = self._loaded()
        encoding = engine.counter.encode(text, add_special_tokens=False)
        return [
            (int(start), int(end)) for start, end in encoding.offsets if end > start
        ]

    # -- embedding (EmbeddingProvider) --------------------------------------------

    def embed_passages(self, texts: Sequence[str]) -> list[Vector]:
        inputs = [self._spec.passage_prefix + text for text in texts]
        engine = self._loaded()
        for text in inputs:
            # Passages are chunked to fit; a longer one would lose its end
            # unnoticed.
            check_token_count(
                len(engine.counter.encode(text).ids), limit=engine.max_tokens
            )
        return self._embed(engine, inputs)

    def embed_query(self, text: str) -> Vector:
        # Not counted: the model's tokenizer cuts a longer query to the
        # model's limit, and the search is answered with what it keeps.
        engine = self._loaded()
        return self._embed(engine, [self._spec.query_prefix + text])[0]

    def _embed(self, engine: _Engine, inputs: list[str]) -> list[Vector]:
        vectors: list[Vector] = []
        for start in range(0, len(inputs), BATCH_SIZE):
            batch = inputs[start : start + BATCH_SIZE]
            results = list(engine.model.embed(batch, batch_size=BATCH_SIZE))
            if len(results) != len(batch):
                raise EmbeddingDimensionMismatch(
                    f"the model returned {len(results)} vectors for {len(batch)} texts"
                )
            vectors.extend(
                finish_vector(result, dimension=self._spec.dimension)
                for result in results
            )
        return vectors


def shared_provider(model_id: str, *, allow_download: bool) -> FastEmbedProvider:
    """The provider of this process for ``model_id`` and this way of loading.

    Raises ``EmbeddingUnavailable`` when the number of threads is not set,
    and ``UnknownModel`` for a model that is neither registered nor listed.
    """
    threads = embedding_threads(os.environ)
    if threads is None:
        raise EmbeddingUnavailable(EMBEDDING_UNAVAILABLE, f"{THREADS_ENV} is not set")
    spec = resolve_spec(model_id)
    key = (model_id, threads, allow_download)
    with _cache_lock:
        provider = _providers.get(key)
    if provider is None:
        made = FastEmbedProvider(spec, threads=threads, allow_download=allow_download)
        with _cache_lock:
            provider = _providers.setdefault(key, made)
    return provider


def _load(
    engine: _Engine,
    spec: ModelSpec,
    threads: int,
    allow_download: bool,
    *,
    gpu: bool = False,
) -> None:
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise EmbeddingUnavailable(
            VECTOR_NOT_INSTALLED, "the embedding library is not installed"
        ) from exc
    _register(spec)
    # The CPU provider is named: with a GPU build of ONNX Runtime installed
    # the library would otherwise pick the GPU on its own. Only the cache
    # build, outside Plone, asks for the GPU. The cache directory is not
    # named: the library then reads it from its own environment variable.
    providers = list(_CPU_PROVIDERS)
    if gpu:
        _find_cuda_libraries()
        providers = [CUDA_PROVIDER]
    try:
        model = TextEmbedding(
            model_name=spec.model_id,
            threads=threads,
            providers=providers,
            local_files_only=not allow_download,
        )
    except ValueError as exc:
        if not gpu:
            raise
        # A build of ONNX Runtime without the GPU refuses the provider.
        raise EmbeddingUnavailable(
            EMBEDDING_UNAVAILABLE, f"the GPU provider is not available ({exc})"
        ) from exc
    taken = session_providers(model)
    if gpu and (not taken or taken[0] != CUDA_PROVIDER):
        # The library only warns when it falls back to the CPU: a build
        # meant for the GPU would run on the CPU unnoticed.
        raise EmbeddingUnavailable(
            EMBEDDING_UNAVAILABLE,
            f"the model did not get the GPU (providers: {taken or 'unknown'})",
        )
    engine.execution = taken[0] if taken else None
    inner = getattr(model, "model", None)
    tokenizer = getattr(inner, "tokenizer", None)
    if tokenizer is None:
        raise EmbeddingUnavailable(EMBEDDING_UNAVAILABLE, "the model has no tokenizer")
    max_tokens = token_limit(spec, truncation_limit(tokenizer))
    # The model's tokenizer cuts at the limit, so it cannot tell whether a
    # text is too long. The copy counts without cutting.
    counter = type(tokenizer).from_str(tokenizer.to_str())
    counter.no_truncation()
    counter.no_padding()
    engine.counter = counter
    engine.max_tokens = max_tokens
    engine.revision = _revision_of(getattr(inner, "_model_dir", None))
    # Last: other threads take a set model as "loaded".
    engine.model = model


def session_providers(model: Any) -> list[str] | None:
    """The execution providers of the model's ONNX Runtime session, in the
    order it uses them; None when the session cannot be reached."""
    session = getattr(getattr(model, "model", None), "model", None)
    get = getattr(session, "get_providers", None)
    if not callable(get):
        return None
    try:
        found = get()
    except Exception:
        return None
    if not isinstance(found, list | tuple) or not all(
        isinstance(n, str) for n in found
    ):
        return None
    return list(found)


def runtime_version() -> str | None:
    """The version of the ONNX Runtime that is imported. With the GPU build
    installed over the CPU build, both distributions are listed, and only
    one is used."""
    try:
        import onnxruntime
    except ImportError:
        return None
    version = getattr(onnxruntime, "__version__", None)
    return version if isinstance(version, str) else None


def _find_cuda_libraries() -> None:
    """Load the CUDA libraries that pip installs with ONNX Runtime's GPU
    build (the extras ``cuda`` and ``cudnn``); without this they are not
    found."""
    try:
        import onnxruntime
    except ImportError:
        return
    preload = getattr(onnxruntime, "preload_dlls", None)
    if callable(preload):
        preload()


def truncation_limit(tokenizer: Any) -> int | None:
    """The length at which the tokenizer cuts its input; None if unknown."""
    truncation = getattr(tokenizer, "truncation", None)
    if not isinstance(truncation, Mapping):
        return None
    limit = truncation.get("max_length")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    return limit


def token_limit(spec: ModelSpec, tokenizer_limit: int | None) -> int:
    """The token limit to chunk and embed with.

    For a model listed by the library it is the tokenizer's; without one,
    nothing is embedded. For a registered model it is the registered value,
    unless the tokenizer cuts earlier: chunks filled to the registered value
    would then lose their end.
    """
    if spec.max_tokens is None:
        if tokenizer_limit is None:
            raise EmbeddingUnavailable(
                EMBEDDING_UNAVAILABLE, "the token limit of the model is not known"
            )
        return tokenizer_limit
    if tokenizer_limit is not None and tokenizer_limit < spec.max_tokens:
        raise EmbeddingUnavailable(
            EMBEDDING_UNAVAILABLE,
            f"the tokenizer cuts at {tokenizer_limit} tokens; the model is "
            f"registered with {spec.max_tokens}",
        )
    return spec.max_tokens


def _revision_of(model_dir: object) -> str | None:
    # The library keeps a model in <cache>/<repository>/snapshots/<revision>.
    if model_dir is None:
        return None
    parts = Path(str(model_dir)).parts
    if "snapshots" in parts[:-1]:
        return parts[parts.index("snapshots") + 1]
    return None


def _register(spec: ModelSpec) -> None:
    """Make the library know a model that it does not list itself."""
    if spec.hf_repo is None:
        return
    from fastembed import TextEmbedding
    from fastembed.common.model_description import ModelSource
    from fastembed.common.model_description import PoolingType

    pooling = _POOLING.get(spec.pooling)
    if pooling is None:
        raise EmbeddingUnavailable(
            EMBEDDING_UNAVAILABLE, f"pooling {spec.pooling!r} is not supported"
        )
    model_file = spec.model_file or "onnx/model.onnx"
    with _registration_lock:
        # The library compares names without case, and refuses a second
        # registration of a name.
        for entry in TextEmbedding.list_supported_models():
            if str(entry.get("model", "")).lower() == spec.model_id.lower():
                _require_same_registration(spec, entry, pooling, model_file)
                return
        TextEmbedding.add_custom_model(
            model=spec.model_id,
            pooling=PoolingType[pooling],
            normalization=False,
            sources=ModelSource(hf=spec.hf_repo),
            dim=spec.dimension,
            model_file=model_file,
        )


def _require_same_registration(
    spec: ModelSpec, entry: Mapping[str, Any], pooling: str, model_file: str
) -> None:
    """Refuse a model that someone else registered differently.

    The registration is shared by the whole process: with another add-on's
    files or pooling under this name, the vectors would be other vectors.
    """
    sources = entry.get("sources")
    hf = sources.get("hf") if isinstance(sources, Mapping) else None
    try:
        from fastembed.text.custom_text_embedding import CustomTextEmbedding

        config = CustomTextEmbedding.POSTPROCESSING_MAPPING.get(str(entry.get("model")))
        registered_pooling = None if config is None else config.pooling.name
    except Exception:
        registered_pooling = None
    same = (
        entry.get("dim") == spec.dimension
        and entry.get("model_file") == model_file
        and hf == spec.hf_repo
        and registered_pooling == pooling
    )
    if not same:
        raise EmbeddingUnavailable(
            EMBEDDING_UNAVAILABLE,
            f"model {spec.model_id!r} is already registered with other settings",
        )
