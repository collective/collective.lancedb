"""The lancedb and pylance ranges in pyproject.toml follow the verified pairs."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from collective.lancedb.compat import VERIFIED_PAIRS

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def declared_range(name: str) -> tuple[str, str]:
    dependencies = tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]
    for dependency in dependencies:
        match = re.fullmatch(rf"{name}>=([\d.]+),<([\d.]+)", dependency)
        if match:
            return match.group(1), match.group(2)
    raise AssertionError(f"{name} has no >=,< range in pyproject.toml")


def next_minor(version: str) -> str:
    major, minor = version_key(version)[:2]
    return f"{major}.{minor + 1}"


def test_ranges_span_the_verified_pairs() -> None:
    for position, name in enumerate(("lancedb", "pylance")):
        versions = sorted((pair[position] for pair in VERIFIED_PAIRS), key=version_key)
        assert declared_range(name) == (versions[0], next_minor(versions[-1])), name
