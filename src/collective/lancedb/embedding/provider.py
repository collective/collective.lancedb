"""The embedding provider.

For now only the parts that need no model:

- the description of a model, registered here or listed by the library;
- the number of threads for embedding, read from the environment;
- the checks and the normalization applied to every vector a model returns.

The provider normalizes vectors itself (L2) instead of relying on how the
model happens to be registered, so the stored vectors and the recorded
contract do not depend on other add-ons in the same process.

This is the only module that may import the embedding library, and only
inside functions: importing this module must work without it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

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

#: The catalog of the library does not state the token limit of a model.
#: This value stands in until the model is loaded; whoever loads a listed
#: model must take the limit from its tokenizer.
CATALOG_MAX_TOKENS = 512
#: The library pools a listed model as its catalog says.
CATALOG_POOLING = "catalog"

_THREADS_RE = re.compile(r"[0-9]+")


class EmbeddingDimensionMismatch(RuntimeError):
    """A vector does not have the dimension of its model."""


class EmbeddingInputTooLong(RuntimeError):
    """A text has more tokens than the model takes.

    The model would drop the end of the text without saying so.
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
            max_tokens=CATALOG_MAX_TOKENS,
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
