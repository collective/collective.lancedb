"""Verified pairs of lancedb and pylance.

lancedb and pylance open the same tables, so they are used as a pair. The
dependency ranges in pyproject.toml span the pairs listed here (lower bound:
the oldest verified pair; upper bound: the next minor release of the newest
one); a test keeps the two in step.

A pair is added here only after the version probes (docs/compat) pass with
it. At start-up an installed pair that is not listed only produces a warning;
a version outside the ranges stops the writer (implemented with the writer).
"""

from __future__ import annotations

VERIFIED_PAIRS: tuple[tuple[str, str], ...] = (
    # (lancedb, pylance)
    ("0.41.0", "14.0.2"),
)
