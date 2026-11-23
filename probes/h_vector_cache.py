"""Probe H: the vector cache table on LanceDB (a table of precomputed
vectors looked up by the hash of a chunk's text).

A table of the cache's shape (a hex sha256 key and a vector of 384
dimensions, a BTREE on the key, the cache's schema metadata), filled with
synthetic vectors by ``merge_insert`` in batches as an import does:

- the time to insert, to index the key, and to insert the same keys again
  (no row is added);
- the time to look up 64, 320 and 512 keys with ``IN`` (most of them
  there), with every row indexed, with rows not indexed yet, and after an
  optimization; whether the plan uses the key's index;
- whether rows repeated within one batch are kept apart (they are not
  removed by ``merge_insert``), and the rows after removing them first;
- the bytes per row before and after old versions are removed, for a hex
  key and for a 32-byte binary key;
- whether the schema metadata survives an optimization, the removal of
  old versions and opening the table again.

Synthetic data only. Run it in the package's environment, on one core:

    taskset -c 0 .venv/bin/python probes/h_vector_cache.py [--rows 100000]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import lancedb
import numpy as np
import pyarrow as pa

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

DIM = 384
BATCH = 10_000
META_KEY = b"collective.lancedb.vector_cache"
META = {META_KEY: b'{"format":"vector-cache-1","model_id":"probe"}'}


def key(i: int) -> str:
    return hashlib.sha256(f"chunk text {i}".encode()).hexdigest()


def schema(key_type: Any = None) -> pa.Schema:
    return pa.schema(
        [
            pa.field("text_sha256", key_type or pa.string(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), DIM), nullable=False),
        ],
        metadata=META,
    )


def batch(rng: np.random.Generator, keys: list[Any], key_type: Any = None) -> pa.Table:
    vectors = rng.standard_normal((len(keys), DIM), dtype=np.float32)
    return pa.table(
        {
            "text_sha256": pa.array(keys, key_type or pa.string()),
            "vector": pa.FixedSizeListArray.from_arrays(
                pa.array(vectors.reshape(-1)), DIM
            ),
        },
        schema=schema(key_type),
    )


def insert(table: Any, data: pa.Table) -> None:
    table.merge_insert("text_sha256").when_not_matched_insert_all().execute(data)


def size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def lookup(
    table: Any, rng: np.random.Generator, rows: int, hit: int, miss: int
) -> dict[str, Any]:
    want = [key(int(i)) for i in rng.choice(rows, hit, replace=False)]
    want += [hashlib.sha256(f"miss {i}".encode()).hexdigest() for i in range(miss)]
    where = "text_sha256 IN (" + ",".join(f"'{k}'" for k in want) + ")"
    times = []
    found = 0
    for _ in range(20):
        started = time.perf_counter()
        found = (
            table.search()
            .where(where)
            .select(["text_sha256"])
            .limit(len(want))
            .to_arrow()
            .num_rows
        )
        times.append(time.perf_counter() - started)
    times.sort()
    return {
        "asked": len(want),
        "there": hit,
        "found": found,
        "median_ms": round(times[10] * 1000, 1),
        "max_ms": round(times[-1] * 1000, 1),
        "plan_uses_index": "ScalarIndexQuery"
        in table.search().where(where).limit(len(want)).explain_plan(True),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100_000)
    rows = parser.parse_args().rows
    rng = np.random.default_rng(20261122)
    result: dict[str, Any] = {"rows": rows, "dimension": DIM, "batch": BATCH}
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        db = lancedb.connect(root / "db")
        table = db.create_table("vector_cache__probe", schema=schema())
        started = time.perf_counter()
        for start in range(0, rows, BATCH):
            insert(
                table,
                batch(rng, [key(i) for i in range(start, min(rows, start + BATCH))]),
            )
        result["insert_s"] = round(time.perf_counter() - started, 2)
        started = time.perf_counter()
        table.create_scalar_index("text_sha256", index_type="BTREE")
        result["index_s"] = round(time.perf_counter() - started, 2)
        started = time.perf_counter()
        insert(table, batch(rng, [key(i) for i in range(min(BATCH, rows))]))
        result["insert_again_s"] = round(time.perf_counter() - started, 2)
        result["rows_after_insert_again"] = table.count_rows()
        result["lookup"] = {
            str(n): lookup(table, rng, rows, hit, n - hit)
            for n, hit in ((64, 48), (320, 256), (512, 448))
        }
        insert(table, batch(rng, [key(i) for i in range(rows, rows + BATCH)]))
        result["lookup_64_with_unindexed_rows"] = lookup(table, rng, rows, 48, 16)
        table.optimize()
        result["lookup_64_after_optimize"] = lookup(table, rng, rows, 48, 16)
        result["unindexed_after_optimize"] = [
            c.num_unindexed_rows
            for c in table.list_indices()
            if list(c.columns) == ["text_sha256"]
        ]
        table.optimize(cleanup_older_than=datetime.timedelta(0))
        reopened = lancedb.connect(root / "db").open_table("vector_cache__probe")
        result["metadata_after_optimize_cleanup_reopen"] = (
            reopened.schema.metadata or {}
        ).get(META_KEY) == META[META_KEY]

        repeated = db.create_table("vector_cache__repeated", schema=schema())
        insert(repeated, batch(rng, [key(1), key(1), key(1), key(2), key(3)]))
        result["repeated_in_one_batch"] = {
            "rows": repeated.count_rows(),
            "rows_of_the_repeated_key": repeated.count_rows(
                f"text_sha256 = '{key(1)}'"
            ),
        }
        first = db.create_table("vector_cache__first", schema=schema())
        data = batch(rng, [key(10), key(10), key(11)])
        _, keep = np.unique(
            np.array(data.column("text_sha256").to_pylist()), return_index=True
        )
        insert(first, data.take(pa.array(sorted(keep))))
        insert(first, batch(rng, [key(10), key(12)]))
        result["repeated_removed_first"] = {
            "rows": first.count_rows(),
            "rows_of_the_key": first.count_rows(f"text_sha256 = '{key(10)}'"),
        }

        sizes: dict[str, Any] = {}
        for kind, key_type in (("hex", pa.string()), ("binary32", pa.binary(32))):
            path = root / f"size-{kind}"
            sized = lancedb.connect(path).create_table(
                "vector_cache__size", schema=schema(key_type)
            )
            for start in range(0, rows, BATCH):
                keys = range(start, min(rows, start + BATCH))
                raw = [hashlib.sha256(f"chunk text {i}".encode()) for i in keys]
                values = [h.hexdigest() if kind == "hex" else h.digest() for h in raw]
                insert(sized, batch(rng, values, key_type))
            sized.create_scalar_index("text_sha256", index_type="BTREE")
            sized.optimize()
            before = size(path)
            sized.optimize(cleanup_older_than=datetime.timedelta(0))
            after = size(path)
            sizes[kind] = {
                "key_and_vector_bytes": (64 if kind == "hex" else 32) + DIM * 4,
                "bytes_per_row_before_cleanup": round(before / rows, 1),
                "bytes_per_row_after_cleanup": round(after / rows, 1),
            }
        result["bytes_per_row"] = sizes
    write_result("h-vector-cache", result)


if __name__ == "__main__":
    main()
