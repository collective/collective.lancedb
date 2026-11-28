#!/usr/bin/env python3
"""Check that the active environment is the one the Makefile expects.

Run with the environment's own Python before the tests:

* Products.CMFPlone must have the expected version (the right series'
  environment is in use, not another one);
* exactly one installed collective.lancedb distribution must be visible;
* every module named with ``--require`` must be importable (the Makefile
  names the embedding library for the combinations that install the extra
  ``[vector]``, so that their tests cannot all be skipped unnoticed).

setuptools writes src/collective.lancedb.egg-info on every editable build.
It is found as a second distribution, but the installed dist-info comes
first on sys.path, so it is harmless while both carry the same version. A
stale one (another version) is reported; `make clean` removes it.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


USAGE = "usage: check_env.py <expected Products.CMFPlone version> [--require MODULE]..."


def parse(argv: list[str]) -> tuple[str, list[str]] | None:
    """The expected version and the required modules, or None if malformed."""
    arguments = argv[1:]
    if not arguments or arguments[0].startswith("-"):
        return None
    rest = arguments[1:]
    if len(rest) % 2 or any(flag != "--require" for flag in rest[::2]):
        return None
    return arguments[0], rest[1::2]


def missing_modules(names: list[str]) -> list[str]:
    missing = []
    for name in names:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    return missing


def main(argv: list[str]) -> int:
    parsed = parse(argv)
    if parsed is None:
        print(USAGE, file=sys.stderr)
        return 2
    expected, required = parsed
    problems = []
    found = importlib.metadata.version("Products.CMFPlone")
    if found != expected:
        problems.append(
            f"environment has Products.CMFPlone {found}, expected {expected}"
        )
    dists = [
        d
        for d in importlib.metadata.distributions()
        if normalize(d.metadata["Name"] or "") == "collective-lancedb"
    ]
    in_src = [d for d in dists if Path(str(d._path)).parent == SRC]  # type: ignore[attr-defined]
    installed = [d for d in dists if d not in in_src]
    if len(installed) != 1:
        problems.append(
            f"found {len(installed)} installed collective.lancedb distributions, "
            "expected 1"
        )
    versions = {d.version for d in dists}
    if len(versions) > 1:
        problems.append(
            "collective.lancedb metadata with different versions "
            f"({', '.join(sorted(versions))}): a stale "
            "src/collective.lancedb.egg-info? run `make clean`"
        )
    problems.extend(
        f"module {name} cannot be imported, but this combination needs it"
        for name in missing_modules(required)
    )
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
