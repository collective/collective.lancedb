"""Rows of a vector cache table, and the checks every backend applies.

A cache row maps the sha256 of a chunk's text to the vector of that text.
The checks and the removal of repeated keys have one definition here, so
the real backend and the fake one agree on what a write keeps.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import pyarrow as pa

from collective.lancedb.backend.schema import CACHE_KEY_RE

#: Keys asked for in one query: an ``IN`` list of this many 64-digit
#: literals stays well below what one statement should carry.
LOOKUP_SLICE = 512


def cache_width(schema: pa.Schema) -> int | None:
    """The vector width of a cache table's schema; None when the columns
    are not a string key and fixed-width float32 vectors."""
    if schema.names[:2] != ["text_sha256", "vector"]:
        return None
    if not pa.types.is_string(schema.field("text_sha256").type):
        return None
    vector = schema.field("vector").type
    if not pa.types.is_fixed_size_list(vector) or not pa.types.is_float32(
        vector.value_type
    ):
        return None
    return int(vector.list_size)


def is_cache_key(key: object) -> bool:
    return isinstance(key, str) and CACHE_KEY_RE.fullmatch(key) is not None


def require_cache_key(key: object) -> str:
    if not isinstance(key, str) or not is_cache_key(key):
        raise ValueError("a cache key is 64 lower-case hex digits")
    return key


def require_cache_keys(keys: Sequence[str]) -> list[str]:
    return [require_cache_key(key) for key in keys]


def distinct_rows(
    rows: Sequence[tuple[str, Sequence[float]]], dimension: int
) -> tuple[list[tuple[str, list[float]]], int]:
    """The rows with the first of each key, and how many were dropped.

    LanceDB's merge does not remove repeated keys within one input: two
    new rows with the same key would both be inserted.
    """
    kept: list[tuple[str, list[float]]] = []
    seen: set[str] = set()
    for key, vector in rows:
        require_cache_key(key)
        if len(vector) != dimension:
            raise ValueError(
                f"a vector has {len(vector)} values; the table takes {dimension}"
            )
        values = [float(value) for value in vector]
        if not all(math.isfinite(value) for value in values):
            raise ValueError("a cache vector has a value that is not finite")
        if key in seen:
            continue
        seen.add(key)
        kept.append((key, values))
    return kept, len(rows) - len(kept)
