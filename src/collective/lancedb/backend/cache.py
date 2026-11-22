"""Rows of a vector cache table, and the checks every backend applies.

A cache row maps the sha256 of a chunk's text to the vector of that text.
The checks and the removal of repeated keys have one definition here, so
the real backend and the fake one agree on what a write keeps.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from collective.lancedb.backend.schema import CACHE_KEY_RE

#: Keys asked for in one query: an ``IN`` list of this many 64-digit
#: literals stays well below what one statement should carry.
LOOKUP_SLICE = 512


def require_cache_key(key: object) -> str:
    if not isinstance(key, str) or CACHE_KEY_RE.fullmatch(key) is None:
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
