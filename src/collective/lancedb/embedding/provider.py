"""The embedding provider.

For now only the parts that need no model:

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

#: Threads used for embedding on this host. There is no default: the right
#: number depends on the host, and without it nothing is embedded.
THREADS_ENV = "COLLECTIVE_LANCEDB_EMBEDDING_THREADS"

#: The normalization named in the embedding contract.
NORMALIZATION = "l2"

_THREADS_RE = re.compile(r"[0-9]+")


class EmbeddingDimensionMismatch(RuntimeError):
    """A vector does not have the dimension of its model."""


class EmbeddingInputTooLong(RuntimeError):
    """A text has more tokens than the model takes.

    The model would drop the end of the text without saying so.
    """


class EmbeddingNotNormalizable(RuntimeError):
    """A vector has no direction: zero length, or a value that is not finite."""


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
