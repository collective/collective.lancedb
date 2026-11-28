"""Helpers shared by the probes.

Results are written as JSON with relative paths and package versions only:
no absolute paths, host names, user names or environment variables.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

RAW = Path(
    os.environ.get("PROBE_RAW_DIR")
    or Path(__file__).resolve().parents[1] / "docs" / "compat" / "raw"
)

PACKAGES = ("lancedb", "pylance", "lance-namespace", "pyarrow", "numpy")


def environment() -> dict[str, Any]:
    versions = {}
    for name in PACKAGES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return {
        "python": platform.python_version(),
        "machine": platform.machine(),
        "packages": versions,
    }


def pair_label() -> str:
    return "lancedb-{lancedb}+pylance-{pylance}".format(**environment()["packages"])


def write_result(probe: str, result: dict[str, Any]) -> Path:
    RAW.mkdir(parents=True, exist_ok=True)
    path = RAW / f"{probe}-{pair_label()}.json"
    payload = {"probe": probe, "environment": environment(), **result}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    print(json.dumps(payload, indent=2, sort_keys=True))
    print(f"written: {path.name}", file=sys.stderr)
    return path
