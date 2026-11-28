"""S3: two writers upsert the same uid at the same time (record only).

Two processes open the same table, report the version they opened, wait on
a barrier and then merge_insert the same uid. Two modes:

(a) write with the handle as opened (no refresh before the write)
(b) checkout_latest() right before the write
(c) not pre-registered, added for the duplicate question: the uid already
    exists before the two writers start (an update rather than an insert),
    no refresh

Each mode runs ITERATIONS times with a fresh uid. Recorded per run: the
versions each writer opened, exceptions (type), and how many rows carry the
uid afterwards (more than one is a duplicate). Budget: 600 s for all modes.
"""

from __future__ import annotations

import multiprocessing as mp
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

ITERATIONS = 50
BUDGET_SECONDS = 600


def row(uid: str, writer: str) -> pa.Table:
    return pa.table(
        {"uid": [uid], "writer": [writer], "generation": [f"{time.time_ns():016x}"]}
    )


def writer(
    uri: str, uid: str, label: str, refresh: bool, barrier: Any, out: Any
) -> None:
    result: dict[str, Any] = {"label": label}
    try:
        table = lancedb.connect(uri).open_table("t")
        result["opened_version"] = table.version
        barrier.wait(timeout=30)
        if refresh:
            table.checkout_latest()
        (
            table.merge_insert("uid")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(row(uid, label))
        )
        result["committed_version"] = table.version
    except Exception as exc:
        result["error"] = type(exc).__name__
        result["message"] = str(exc)[:200]
    out.put(result)


def run_mode(
    directory: Path, refresh: bool, deadline: float, existing: bool = False
) -> dict[str, Any]:
    name = "existing" if existing else ("refresh" if refresh else "no-refresh")
    uri = str(directory / name)
    db = lancedb.connect(uri)
    db.create_table(
        "t", pa.table({"uid": ["seed"], "writer": ["seed"], "generation": ["0"]})
    )
    ctx = mp.get_context("spawn")
    runs = []
    for i in range(ITERATIONS):
        if time.monotonic() > deadline:
            break
        uid = f"uid-{i:03d}"
        if existing:
            lancedb.connect(uri).open_table("t").add(row(uid, "seed"))
        barrier = ctx.Barrier(2)
        out = ctx.Queue()
        procs = [
            ctx.Process(target=writer, args=(uri, uid, label, refresh, barrier, out))
            for label in ("w1", "w2")
        ]
        for p in procs:
            p.start()
        reports = [out.get(timeout=60) for _ in procs]
        for p in procs:
            p.join(timeout=60)
        table = lancedb.connect(uri).open_table("t")
        rows = table.search().where(f"uid = '{uid}'").limit(10).to_arrow()
        runs.append(
            {
                "uid": uid,
                "rows_with_uid": rows.num_rows,
                "same_opened_version": len({r.get("opened_version") for r in reports})
                == 1,
                "writers": sorted(reports, key=lambda r: r["label"]),
            }
        )
    # Cross-check of the per-uid counts against the whole table.
    total_rows = lancedb.connect(uri).open_table("t").count_rows()
    counted = 1 + sum(r["rows_with_uid"] for r in runs)  # 1 = the seed row
    # In mode (c) the pre-existing row of each uid is replaced, not kept.
    duplicates = sum(1 for r in runs if r["rows_with_uid"] > 1)
    errors = Counter(
        w.get("error") for r in runs for w in r["writers"] if w.get("error")
    )
    return {
        "runs": len(runs),
        "runs_with_duplicate": duplicates,
        "table_rows": total_rows,
        "table_rows_match_per_uid_counts": total_rows == counted,
        "runs_with_same_opened_version": sum(
            1 for r in runs if r["same_opened_version"]
        ),
        "errors_by_type": dict(errors),
        "row_counts": dict(Counter(r["rows_with_uid"] for r in runs)),
        "detail": runs,
    }


def main() -> int:
    start = time.monotonic()
    deadline = start + BUDGET_SECONDS
    with tempfile.TemporaryDirectory() as tmp:
        modes = {
            "a_no_refresh": run_mode(Path(tmp), refresh=False, deadline=deadline),
            "b_refresh": run_mode(Path(tmp), refresh=True, deadline=deadline),
            "c_existing_uid": run_mode(
                Path(tmp), refresh=False, deadline=deadline, existing=True
            ),
        }
    elapsed = round(time.monotonic() - start, 1)
    complete = all(m["runs"] == ITERATIONS for m in modes.values())
    summary = {
        mode: {k: v for k, v in m.items() if k != "detail"} for mode, m in modes.items()
    }
    summary["elapsed_seconds"] = elapsed
    summary["outcome"] = "completed" if complete else "stopped at the budget"
    print(summary, file=sys.stderr)
    write_result("s3", {"iterations": ITERATIONS, "summary": summary, "modes": modes})
    return 0


if __name__ == "__main__":
    sys.exit(main())
