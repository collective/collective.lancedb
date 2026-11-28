#!/usr/bin/env python3
"""Check that the active environment is the one the Makefile expects.

Run with the environment's own Python before the tests:

* Products.CMFPlone must have the expected version (the right series'
  environment is in use, not another one);
* exactly one installed collective.lancedb distribution must be visible.

setuptools writes src/collective.lancedb.egg-info on every editable build.
It is found as a second distribution, but the installed dist-info comes
first on sys.path, so it is harmless while both carry the same version. A
stale one (another version) is reported; `make clean` removes it.
"""

from __future__ import annotations

import importlib.metadata
import re
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(
            "usage: check_env.py <expected Products.CMFPlone version>",
            file=sys.stderr,
        )
        return 2
    expected = argv[1]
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
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
