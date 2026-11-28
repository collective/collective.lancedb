"""Verified pairs of lancedb and pylance.

lancedb and pylance open the same tables, so they are used as a pair. The
dependency ranges in pyproject.toml span the pairs listed here (lower bound:
the oldest verified pair; upper bound: the next minor release of the newest
one); a test keeps the two in step.

A pair is added here only after the version probes (docs/compat) pass with
it. At start-up an installed pair that is not listed only produces a warning;
a version outside the ranges stops the writer (``check_installed``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import metadata
from typing import Literal

VERIFIED_PAIRS: tuple[tuple[str, str], ...] = (
    # (lancedb, pylance)
    ("0.41.0", "14.0.2"),
    ("0.41.0", "14.0.3"),
)


Status = Literal["verified", "unverified", "out_of_range"]


@dataclass(frozen=True)
class CompatReport:
    lancedb: str
    pylance: str
    #: verified: a listed pair. unverified: not listed, but each version is
    #: inside the supported range (a warning). out_of_range: outside it (the
    #: process does not become the writer).
    status: Status


_RELEASE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")


def _release(version: str) -> tuple[int, int, int]:
    match = _RELEASE.match(version)
    if match is None:
        raise ValueError(f"cannot read the version {version!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def _in_range(version: str, position: int) -> bool:
    # The supported range is the one pyproject.toml declares: from the oldest
    # verified version up to (not including) the next minor of the newest.
    listed = sorted(_release(pair[position]) for pair in VERIFIED_PAIRS)
    lowest, highest = listed[0], listed[-1]
    upper = (highest[0], highest[1] + 1, 0)
    return lowest <= _release(version) < upper


def classify(lancedb: str, pylance: str) -> CompatReport:
    """How the pair ``lancedb`` / ``pylance`` relates to the verified pairs."""
    status: Status
    if (lancedb, pylance) in VERIFIED_PAIRS:
        status = "verified"
    elif _in_range(lancedb, 0) and _in_range(pylance, 1):
        status = "unverified"
    else:
        status = "out_of_range"
    return CompatReport(lancedb=lancedb, pylance=pylance, status=status)


def check_installed() -> CompatReport:
    """Classify the installed lancedb and pylance."""
    return classify(metadata.version("lancedb"), metadata.version("pylance"))
