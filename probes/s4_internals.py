"""S4: the Lance crates inside the wheels, and how a local commit is made.

Record only, no pass or fail.

1. The compiled libraries of lancedb and pylance embed the paths of the Rust
   crates they were built from (``<crate>-<version>/src/...``). The versions
   of the lance crates and of object_store are read from there.
2. A table is written to a local directory under strace, and the file
   system calls that publish a manifest in ``_versions/`` are counted
   (hard link versus rename). Run with ``--trace <file>`` after writing with
   ``--write <dir>`` under ``strace -f -e trace=link,linkat,rename,renameat,renameat2``.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

CRATE_RE = re.compile(
    rb"/((?:lance|lance-[a-z-]+|lancedb|object_store))-(\d+\.\d+\.\d+)/src/"
)


def crate_versions(package: str) -> dict[str, list[str]]:
    module = __import__(package)
    root = Path(module.__file__).resolve().parent
    found: dict[str, set[str]] = defaultdict(set)
    for lib in root.rglob("*.so"):
        data = lib.read_bytes()
        for name, version in CRATE_RE.findall(data):
            found[name.decode()].add(version.decode())
    return {k: sorted(v) for k, v in sorted(found.items())}


def write_table(directory: Path) -> None:
    import lancedb
    import pyarrow as pa

    db = lancedb.connect(str(directory))
    table = db.create_table("t", pa.table({"id": [1, 2], "text": ["a", "b"]}))
    table.add(pa.table({"id": [3], "text": ["c"]}))


def count_trace(trace: Path) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for line in trace.read_text(errors="replace").splitlines():
        match = re.search(r"\b(link|linkat|rename|renameat|renameat2)\(", line)
        if match and "_versions/" in line and "manifest" in line:
            outcome = "ok" if re.search(r"= 0$", line) else "error"
            counts[f"{match.group(1)}:{outcome}"] += 1
    return dict(sorted(counts.items()))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", type=Path, help="write a table into this directory")
    parser.add_argument("--trace", type=Path, help="strace output of a --write run")
    args = parser.parse_args()

    if args.write:
        write_table(args.write)
        return 0

    sys.path.insert(0, str(Path(__file__).parent))
    from common import write_result

    result: dict[str, object] = {
        "crates": {pkg: crate_versions(pkg) for pkg in ("lancedb", "lance")},
    }
    if args.trace:
        result["manifest_publish_calls"] = count_trace(args.trace)
    write_result("s4", result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
