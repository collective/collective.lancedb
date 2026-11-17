"""S5: can a local fsync be enabled from the lancedb connection?

The option is passed as a storage option of the connection. An unknown
option may be ignored silently, so the effect is measured: the write runs
under strace with and without the option, and the fsync and fdatasync
calls are counted. The time of ADDS commits of ROWS_PER_ADD rows each is
recorded as well. Budget: 600 s.

    s5_fsync.py --write <dir> --option <true|false|unset>   (run under strace)
    s5_fsync.py --write <dir> --option lance-true            (pylance write_dataset)
    s5_fsync.py --write <dir> --option control               (os.fsync once)
    s5_fsync.py --summarize <trace-dir>                      (writes the result)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

OPTION = "local_fsync"
ADDS = 10
ROWS_PER_ADD = 100


def write(directory: Path, option: str) -> None:
    import lancedb
    import pyarrow as pa

    start = time.monotonic()
    error = None
    if option == "control":
        # Positive control of the counting: exactly one fsync.
        directory.mkdir(parents=True)
        with open(directory / "f", "wb") as handle:
            handle.write(b"x")
            handle.flush()
            os.fsync(handle.fileno())
        timing = {"seconds": round(time.monotonic() - start, 3), "error": None}
        (directory.parent / f"timing-{option}.json").write_text(json.dumps(timing))
        return
    if option == "lance-true":
        import lance

        try:
            for i in range(ADDS + 1):
                uids = [f"uid-{i}-{j}" for j in range(ROWS_PER_ADD)]
                lance.write_dataset(
                    pa.table({"uid": uids, "text": ["x"] * ROWS_PER_ADD}),
                    str(directory / "t.lance"),
                    mode="append",
                    storage_options={OPTION: "true"},
                )
        except Exception as exc:  # recorded, not raised
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
        timing = {"seconds": round(time.monotonic() - start, 3), "error": error}
        (directory.parent / f"timing-{option}.json").write_text(json.dumps(timing))
        return
    storage_options = {} if option == "unset" else {OPTION: option}
    try:
        db = lancedb.connect(str(directory), storage_options=storage_options)
        table = db.create_table("t", pa.table({"uid": ["seed"], "text": ["seed"]}))
        for i in range(ADDS):
            uids = [f"uid-{i}-{j}" for j in range(ROWS_PER_ADD)]
            table.add(pa.table({"uid": uids, "text": ["x"] * ROWS_PER_ADD}))
    except Exception as exc:  # recorded, not raised
        error = f"{type(exc).__name__}: {str(exc)[:200]}"
    timing = {"seconds": round(time.monotonic() - start, 3), "error": error}
    (directory.parent / f"timing-{option}.json").write_text(json.dumps(timing))


def count_calls(trace: Path) -> dict[str, int]:
    counts = {"fsync": 0, "fdatasync": 0}
    for line in trace.read_text(errors="replace").splitlines():
        match = re.search(r"\b(fsync|fdatasync)\(", line)
        if match and "unfinished" not in line:
            counts[match.group(1)] += 1
    return counts


def summarize(trace_dir: Path) -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    from common import write_result

    modes = {}
    for option in ("unset", "false", "true", "lance-true", "control"):
        timing = json.loads((trace_dir / f"timing-{option}.json").read_text())
        modes[option] = {
            **timing,
            "calls": count_calls(trace_dir / f"trace-{option}.txt"),
        }
    unset_calls = sum(modes["unset"]["calls"].values())
    true_calls = sum(modes["true"]["calls"].values())
    lance_calls = sum(modes["lance-true"]["calls"].values())
    summary = {
        "option": OPTION,
        "counting_control_ok": modes["control"]["calls"]["fsync"] == 1,
        "takes_effect_through_pylance": modes["lance-true"]["error"] is None
        and lance_calls > unset_calls,
        "accepted": modes["true"]["error"] is None,
        "takes_effect": modes["true"]["error"] is None and true_calls > unset_calls,
        "commits": ADDS + 1,
    }
    write_result("s5", {"modes": modes, "summary": summary})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", type=Path)
    parser.add_argument(
        "--option", choices=("true", "false", "unset", "lance-true", "control")
    )
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    if args.write:
        write(args.write, args.option)
    elif args.summarize:
        summarize(args.summarize)
    else:
        parser.error("--write or --summarize is required")
    return 0


if __name__ == "__main__":
    sys.exit(main())
