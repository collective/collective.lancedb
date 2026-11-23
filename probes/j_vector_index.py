"""Probe J: the approximate index of the vectors of the chunks table.

Chunks-like tables of synthetic vectors (384 dimensions, 200 clusters,
documents of 1 to 20 chunks, permission tokens of four sizes), indexed as
the package indexes them (``IvfSq``, cosine) and searched as it searches
(at least 20 partitions probed, refine factor 1), against the full scan:

- ``stages``: the time of a full scan and of an index search (304 and 1,801
  rows), the time to make the index and its size, at several table sizes;
- ``quality``: the distances, the share of the full scan's best chunks
  (303) and documents (101) the index finds, rows outside the permission,
  short returns, the same rows for the same request, an older handle,
  unindexed rows, maintenance and compaction, the index made again;
- ``small``: ties at the boundary, a search past an index of another
  distance, writes from another connection while the index is made;
- ``list-indices``: the time to list the indexes of a table;
- ``race``: writes from another connection at ten times during the making
  of the index;
- ``memory``: the memory of making the index alone, in a process that only
  opens the table and makes it.

Synthetic data only. Run it in the package's environment, on one core:

    taskset -c 0 .venv/bin/python probes/j_vector_index.py stages
    taskset -c 0 .venv/bin/python probes/j_vector_index.py quality [--rows 300000]
"""

# The closures in loops are called before the loop moves on.
# ruff: noqa: B023

from __future__ import annotations

import argparse
import json
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import lance
import lancedb
import numpy as np
import pyarrow as pa
from lancedb.index import IvfFlat
from lancedb.index import IvfSq

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

DIM = 384
CLUSTERS = 200
GROUPS = ["all", "narrow", "tiny", "skewed"]
D = 1800
TOL_DISTANCE = 1e-4
TIE = 1e-6
rng = np.random.default_rng(7)
centers = None


RESULTS: list[dict[str, Any]] = []


def out(**kw: Any) -> None:
    kw["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    RESULTS.append(kw)
    print(json.dumps(kw, default=str), flush=True)


def unit(a):
    return a / np.linalg.norm(a, axis=1, keepdims=True)


def setup_centers():
    global centers
    centers = unit(rng.normal(size=(CLUSTERS, DIM)).astype(np.float32))


def make(n_rows, start_doc=0, max_chunks=1):
    """Rows of documents with 1..max_chunks chunks; a document's chunks
    share a cluster. Returns (table, vectors)."""
    uids, idx, clusters = [], [], []
    doc = start_doc
    while len(uids) < n_rows:
        k = int(rng.integers(1, max_chunks + 1))
        c = int(rng.integers(0, CLUSTERS))
        for i in range(min(k, n_rows - len(uids))):
            uids.append(f"u{doc:08d}")
            idx.append(i)
            clusters.append(c)
        doc += 1
    clusters = np.array(clusters)
    vec = unit(
        centers[clusters] + 0.35 * rng.normal(size=(n_rows, DIM)).astype(np.float32)
    )
    acl = []
    for u, c in zip(uids, clusters, strict=True):
        d = int(u[1:])
        tokens = ["all"]
        if d % 100 == 0:
            tokens.append("narrow")
        if d % 6000 == 0:
            tokens.append("tiny")
        if c < 5 and d % 5 == 0:
            tokens.append("skewed")
        acl.append(tokens)
    table = pa.table(
        {
            "uid": uids,
            "chunk_index": pa.array(np.array(idx, dtype=np.int32)),
            "vector": pa.FixedSizeListArray.from_arrays(pa.array(vec.reshape(-1)), DIM),
            "allowed_roles_and_users": acl,
        }
    )
    return table, vec, doc


def build_table(db, name, n_rows, max_chunks=1, batch=50_000):
    """The table made in batches, to keep the peak memory low. Returns
    (table, next_doc, documents per group)."""
    t, doc, docs = None, 0, {g: set() for g in GROUPS}
    left = n_rows
    while left > 0:
        data, _, doc = make(min(batch, left), start_doc=doc, max_chunks=max_chunks)
        left -= data.num_rows
        for u, a in zip(
            data.column("uid").to_pylist(),
            data.column("allowed_roles_and_users").to_pylist(),
            strict=True,
        ):
            for g in a:
                docs[g].add(u)
        if t is None:
            t = db.create_table(name, data)
        else:
            t.add(data)
        del data
    return t, doc, {g: len(v) for g, v in docs.items()}


def where(group):
    return f"array_has_any(allowed_roles_and_users, ['{group}'])"


def search(
    t,
    q,
    group,
    limit,
    index=False,
    columns=("uid", "chunk_index", "allowed_roles_and_users", "vector"),
):
    b = t.search(q.tolist()).distance_type("cosine").where(where(group), prefilter=True)
    if index:
        b = b.minimum_nprobes(20).maximum_nprobes(0).refine_factor(1)
    else:
        b = b.bypass_vector_index()
    return b.select([*columns, "_distance"]).limit(limit).to_list()


def ordered(rows):
    return sorted(rows, key=lambda r: (r["_distance"], r["uid"], r["chunk_index"]))


def timed(fn, repeat=3):
    times, result = [], None
    for _ in range(repeat):
        s = time.perf_counter()
        result = fn()
        times.append(time.perf_counter() - s)
    return result, round(sorted(times)[len(times) // 2] * 1000, 1)


def queries(n):
    return unit(
        centers[rng.integers(0, CLUSTERS, size=n)]
        + 0.35 * rng.normal(size=(n, DIM)).astype(np.float32)
    )


def vector_config(t):
    found = [c for c in t.list_indices() if list(c.columns) == ["vector"]]
    return found[0] if found else None


def config_dict(c):
    if c is None:
        return None
    return dict(
        type=c.index_type,
        details=c.index_details,
        uuid=c.index_uuid,
        segments=c.num_segments,
        indexed=c.num_indexed_rows,
        unindexed=c.num_unindexed_rows,
    )


def du(path):
    return int(subprocess.check_output(["du", "-sb", str(path)]).split()[0])


def visible(t, group):
    return t.count_rows(where(group))


def chunk_recall(flat, got, k, n_visible):
    """The share of the full scan's best ``k`` chunks (T) found. None when
    T is empty (judged apart: got must be empty too); else
    min(correct, |T|) / |T| over the top |T| of got, a row at the distance
    of T's last row counting as correct."""
    truth = ordered(flat)[:k]
    if not truth:
        return None if not got else -1.0
    keys = {(r["uid"], r["chunk_index"]) for r in truth}
    last = truth[-1]["_distance"]
    mine = ordered(got)[: len(truth)]
    good = sum(
        1
        for r in mine
        if (r["uid"], r["chunk_index"]) in keys or r["_distance"] <= last + TIE
    )
    return min(good, len(truth)) / len(truth)


def aggregate(rows):
    best = {}
    for r in ordered(rows):
        best.setdefault(r["uid"], r["_distance"])
    return sorted(best.items(), key=lambda x: (x[1], x[0]))


def doc_recall(flat, got, k, n_docs):
    truth = aggregate(ordered(flat)[:303])[:k]
    if not truth:
        return None if not got else -1.0
    keys = {u for u, _ in truth}
    last = truth[-1][1]
    mine = aggregate(ordered(got)[:303])[: len(truth)]
    good = sum(1 for u, d in mine if u in keys or d <= last + TIE)
    return min(good, len(truth)) / len(truth)


def max_distance_error(q, rows):
    worst = 0.0
    for r in rows:
        v = np.asarray(r["vector"], dtype=np.float64)
        exact = 1.0 - float(np.dot(q.astype(np.float64), v / np.linalg.norm(v)))
        worst = max(worst, abs(exact - float(r["_distance"])))
    return worst


def measure(t, label, qs, docs_of_group):
    for group in GROUPS:
        n_vis = visible(t, group)
        rc, rd, errs, outside, ms304, ms_d, shorts = [], [], [], 0, [], [], []
        for q in qs:
            flat = search(t, q, group, 303)
            got, took = timed(lambda: search(t, q, group, 303, True))
            ms304.append(took)
            errs.append(max_distance_error(q, got))
            outside += sum(1 for r in got if group not in r["allowed_roles_and_users"])
            rc.append(chunk_recall(flat, got, 303, n_vis))
            rd.append(doc_recall(flat, got, 101, docs_of_group[group]))
            deep, took_d = timed(
                lambda: search(t, q, group, D + 1, True, columns=("uid", "chunk_index"))
            )
            ms_d.append(took_d)
            shorts.append(len(deep))
        empty_bad = sum(1 for x in rc + rd if x == -1.0)
        empty_ok = sum(1 for x in rc if x is None)
        rc = [x for x in rc if x is not None and x >= 0] or [1.0]
        rd = [x for x in rd if x is not None and x >= 0] or [1.0]
        out(
            step="quality",
            label=label,
            group=group,
            visible=n_vis,
            empty_T_ok=empty_ok,
            empty_T_bad=empty_bad,
            p50_ms_304=sorted(ms304)[len(ms304) // 2],
            p50_ms_1801=sorted(ms_d)[len(ms_d) // 2],
            chunk_recall_mean=round(float(np.mean(rc)), 4),
            chunk_recall_min=round(min(rc), 4),
            doc_recall_mean=round(float(np.mean(rd)), 4),
            doc_recall_min=round(min(rd), 4),
            max_distance_error=max(errs),
            outside_rows=outside,
            short_return_equals_visible=(
                all(s == n_vis for s in shorts) if n_vis <= D else None
            ),
            returned_1801=sorted(set(shorts))[:3],
        )


def part_stages(sizes):
    setup_centers()
    qs = queries(10)
    for n in sizes:
        directory = Path(tempfile.mkdtemp())
        db = lancedb.connect(directory)
        t, _, _ = build_table(db, "chunks", n)
        t.create_scalar_index("allowed_roles_and_users", index_type="LABEL_LIST")
        flat = [
            timed(lambda: search(t, q, "all", lim, False, columns=("uid",)))[1]
            for q in qs
            for lim in (304,)
        ]
        flat_d = [
            timed(lambda: search(t, q, "all", D + 1, False, columns=("uid",)))[1]
            for q in qs
        ]
        size0 = du(directory)
        s = time.perf_counter()
        t.create_index("vector", config=IvfSq(distance_type="cosine"), replace=True)
        build = round(time.perf_counter() - s, 1)
        idx = [
            timed(lambda: search(t, q, "all", 304, True, columns=("uid",)))[1]
            for q in qs
        ]
        idx_d = [
            timed(lambda: search(t, q, "all", D + 1, True, columns=("uid",)))[1]
            for q in qs
        ]
        out(
            step="stage",
            rows=n,
            build_s=build,
            index_bytes=du(directory) - size0,
            flat_p50_304=sorted(flat)[5],
            flat_p50_1801=sorted(flat_d)[5],
            index_p50_304=sorted(idx)[5],
            index_p50_1801=sorted(idx_d)[5],
            config=config_dict(vector_config(t)),
        )
        shutil.rmtree(directory)


def part_quality(rows):
    setup_centers()
    from collective.lancedb.backend.maintenance import maintain_table
    from collective.lancedb.backend.records import MaintenancePolicy

    directory = Path(tempfile.mkdtemp())
    db = lancedb.connect(directory)
    t, next_doc, docs_of_group = build_table(db, "chunks", rows, max_chunks=20)
    t.create_scalar_index("uid")
    t.create_scalar_index("allowed_roles_and_users", index_type="LABEL_LIST")
    out(
        step="versions",
        lancedb=lancedb.__version__,
        pylance=lance.__version__,
        rows=rows,
        docs={g: docs_of_group[g] for g in GROUPS},
    )
    qs = queries(10)
    old = db.open_table("chunks")  # a reader's handle opened before the index
    s = time.perf_counter()
    t.create_index("vector", config=IvfSq(distance_type="cosine"), replace=True)
    out(
        step="build",
        seconds=round(time.perf_counter() - s, 1),
        config=config_dict(vector_config(t)),
    )
    first_uuid = vector_config(t).index_uuid
    measure(t, "ivfsq", qs, docs_of_group)

    # Repeat determinism and pages cut from the same D + 1 rows.
    q = qs[0]
    sets = [
        tuple(
            (r["uid"], r["chunk_index"])
            for r in ordered(
                search(t, q, "all", D + 1, True, columns=("uid", "chunk_index"))
            )
        )
        for _ in range(5)
    ]
    out(step="repeat", same=len(set(sets)) == 1)

    # The old handle: still answers; after checkout_latest, it sees the index.
    rows_old = old.search(q.tolist()).distance_type("cosine").limit(5).to_list()
    plan_old = old.search(q.tolist()).distance_type("cosine").limit(5).explain_plan()
    old.checkout_latest()
    out(
        step="old_handle",
        answered=len(rows_old),
        plan_before=plan_old[:300],
        config_after=config_dict(vector_config(old)),
    )

    # Unindexed rows: a new nearest row is found before maintenance.
    extra, extra_vec, next_doc = make(10_000, start_doc=next_doc)
    t.add(extra)
    got = search(t, extra_vec[0], "all", 304, True, columns=("uid", "chunk_index"))
    out(
        step="unindexed",
        found_new=(got[0]["uid"], got[0]["chunk_index"])
        == (extra.column("uid")[0].as_py(), 0),
        config=config_dict(vector_config(t)),
    )

    for round_ in range(10):
        more, _, next_doc = make(1_000, start_doc=next_doc)
        t.add(more)
        report = maintain_table(t, "chunks", MaintenancePolicy(retention_seconds=900))
        c = vector_config(t)
        out(
            step="maintain",
            round=round_,
            uuid_same=c.index_uuid == first_uuid,
            segments=c.num_segments,
            unindexed=c.num_unindexed_rows,
            steps=[(s.name, s.ran, s.error) for s in report.steps],
        )
    t.compact_files()
    out(
        step="compacted",
        config=config_dict(vector_config(t)),
        uuid_same=vector_config(t).index_uuid == first_uuid,
    )
    measure(t, "ivfsq_after_maintain", qs, docs_of_group)

    t.create_index("vector", config=IvfSq(distance_type="cosine"), replace=True)
    measure(t, "ivfsq_rebuilt", qs, docs_of_group)
    out(step="done")


def part_small(race_rows):
    setup_centers()
    # 1. Ties at the boundary: 400 rows of one vector in 5,000.
    directory = Path(tempfile.mkdtemp())
    db = lancedb.connect(directory)
    data, vec, _ = make(5_000)
    same = vec[0]
    vectors = vec.copy()
    tied = rng.choice(np.arange(1, 5_000), size=400, replace=False)
    vectors[tied] = same
    vectors[0] = same
    data = data.set_column(
        2,
        "vector",
        pa.FixedSizeListArray.from_arrays(pa.array(vectors.reshape(-1)), DIM),
    )
    t = db.create_table("ties", data)
    t.create_index(
        "vector", config=IvfSq(distance_type="cosine", num_partitions=8), replace=True
    )
    depth = 50

    def fetch():
        return ordered(
            search(t, same, "all", depth + 1, True, columns=("uid", "chunk_index"))
        )

    runs = [
        tuple((r["uid"], r["chunk_index"]) for r in fetch()[:depth]) for _ in range(10)
    ]
    pages = []
    base = fetch()[:depth]
    for off in range(0, depth, 7):
        pages.extend((r["uid"], r["chunk_index"]) for r in base[off : off + 7])
    out(
        step="ties",
        tied_rows=401,
        depth=depth,
        repeat_same=len(set(runs)) == 1,
        distinct_sets=len(set(runs)),
        pages_no_overlap=len(pages) == len(set(pages)) == depth,
        chosen=sorted(runs[0])[:5],
    )

    # 2. Bypass over an L2 index: same rows and distances as the flat scan.
    t2 = db.create_table("l2", make(5_000)[0])
    t2.create_index(
        "vector", config=IvfFlat(distance_type="l2", num_partitions=8), replace=True
    )
    q = queries(1)[0]
    flat = ordered(
        t2.search(q.tolist())
        .distance_type("cosine")
        .bypass_vector_index()
        .limit(50)
        .to_list()
    )
    plain = ordered(t2.search(q.tolist()).distance_type("cosine").limit(50).to_list())
    plan_bypass = (
        t2.search(q.tolist())
        .distance_type("cosine")
        .bypass_vector_index()
        .limit(50)
        .explain_plan()
    )
    plan_plain = t2.search(q.tolist()).distance_type("cosine").limit(50).explain_plan()
    out(
        step="bypass_l2",
        config=config_dict(vector_config(t2)),
        plain_equals_flat=[(r["uid"], r["chunk_index"]) for r in plain]
        == [(r["uid"], r["chunk_index"]) for r in flat],
        plan_bypass=plan_bypass[:400],
        plan_plain=plan_plain[:400],
    )

    # 3. Writes from another connection while create_index runs.
    t3, next_doc, _ = build_table(db, "race", race_rows)
    other = lancedb.connect(directory).open_table("race")
    errors = []

    def build():
        try:
            t3.create_index(
                "vector", config=IvfSq(distance_type="cosine"), replace=True
            )
        except Exception as exc:  # recorded, not raised
            errors.append(type(exc).__name__ + ": " + str(exc)[:200])

    th = threading.Thread(target=build)
    th.start()
    time.sleep(0.2)
    added, _, _ = make(1_000, start_doc=next_doc)
    other.add(added)
    other.delete("uid = 'u00000001'")
    other.update(where="uid = 'u00000002'", values={"chunk_index": 77})
    writes_done_while_building = th.is_alive()
    th.join()
    t3.checkout_latest()
    out(
        step="race",
        writes_done_while_building=writes_done_while_building,
        build_errors=errors,
        rows=t3.count_rows(),
        expected=race_rows + 1_000 - 1,
        deleted_gone=t3.count_rows("uid = 'u00000001'") == 0,
        updated_kept=t3.count_rows("uid = 'u00000002' AND chunk_index = 77") == 1,
        config=config_dict(vector_config(t3)),
    )
    out(step="done")


def part_list_indices(rows):
    setup_centers()
    directory = Path(tempfile.mkdtemp())
    db = lancedb.connect(directory)
    t, _, _ = build_table(db, "chunks", rows)
    t.create_scalar_index("uid")
    t.create_scalar_index("allowed_roles_and_users", index_type="LABEL_LIST")

    def timed_list(label, table):
        runs = []
        for _ in range(50):
            started = time.perf_counter()
            table.list_indices()
            runs.append((time.perf_counter() - started) * 1000)
        out(
            step=label,
            rows=rows,
            p50_ms=round(statistics.median(runs), 3),
            max_ms=round(max(runs), 3),
            first_ms=round(runs[0], 3),
        )

    timed_list("scalar_only", t)
    timed_list("scalar_only_reopened", lancedb.connect(directory).open_table("chunks"))
    t.create_index("vector", config=IvfSq(distance_type="cosine"), replace=True)
    timed_list("with_vector_index", t)
    timed_list(
        "with_vector_index_reopened", lancedb.connect(directory).open_table("chunks")
    )
    shutil.rmtree(directory)


def part_race(rows):
    setup_centers()
    for run, delay in enumerate([0.0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.7, 0.9, 1.1, 1.4]):
        directory = Path(tempfile.mkdtemp())
        db = lancedb.connect(directory)
        t, next_doc, _ = build_table(db, "race", rows)
        other = lancedb.connect(directory).open_table("race")
        errors, timing = [], {}

        def build():
            timing["start"] = time.perf_counter()
            try:
                t.create_index(
                    "vector", config=IvfSq(distance_type="cosine"), replace=True
                )
            except Exception as exc:  # recorded, not raised
                errors.append(type(exc).__name__ + ": " + str(exc)[:200])
            timing["end"] = time.perf_counter()

        thread = threading.Thread(target=build)
        thread.start()
        time.sleep(delay)
        began = time.perf_counter()
        added, _, _ = make(1_000, start_doc=next_doc)
        first_added = added.column("uid")[0].as_py()
        write_errors = []
        for name, op in (
            ("add", lambda: other.add(added)),
            ("delete", lambda: other.delete(f"uid = 'u{run + 1:08d}'")),
            (
                "update",
                lambda: other.update(
                    where=f"uid = 'u{run + 100:08d}'", values={"chunk_index": 77}
                ),
            ),
        ):
            try:
                op()
            except Exception as exc:
                write_errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
        ended = time.perf_counter()
        thread.join()
        t.checkout_latest()
        config = vector_config(t)
        out(
            step="race",
            run=run,
            delay_s=delay,
            build_s=round(timing["end"] - timing["start"], 2),
            writes_overlapped_build=began < timing["end"] and ended > timing["start"],
            build_errors=errors,
            write_errors=write_errors,
            rows=t.count_rows(),
            expected=rows + 1_000 - 1,
            deleted_gone=t.count_rows(f"uid = 'u{run + 1:08d}'") == 0,
            updated_kept=t.count_rows(f"uid = 'u{run + 100:08d}' AND chunk_index = 77")
            >= 1,
            added_kept=t.count_rows(f"uid >= '{first_added}'") >= 1_000,
            index=config_dict(config),
        )
        shutil.rmtree(directory)


def rss_mb():
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024)
    return None


def part_memory_child(directory):
    """Only opens the table and makes the index: the memory is the index's."""
    table = lancedb.connect(directory).open_table("chunks")
    table.count_rows()
    opened = rss_mb()
    started = time.perf_counter()
    table.create_index("vector", config=IvfSq(distance_type="cosine"), replace=True)
    seconds = round(time.perf_counter() - started, 1)
    peak = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    print(
        json.dumps(
            {
                "index_process_rss_after_open_mb": opened,
                "index_process_peak_rss_mb": peak,
                "index_process_peak_minus_open_mb": peak - opened,
                "build_s": seconds,
            }
        )
    )


def part_memory(rows):
    setup_centers()
    directory = Path(tempfile.mkdtemp())
    db = lancedb.connect(directory)
    build_table(db, "chunks", rows, max_chunks=20)
    del db
    child = subprocess.run(
        [sys.executable, __file__, "memory-child", "--directory", str(directory)],
        check=True,
        capture_output=True,
        text=True,
    )
    out(
        step="memory",
        rows=rows,
        dimension=DIM,
        **json.loads(child.stdout.strip().splitlines()[-1]),
    )
    shutil.rmtree(directory)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "part",
        choices=(
            "stages",
            "quality",
            "small",
            "list-indices",
            "race",
            "memory",
            "memory-child",
        ),
    )
    parser.add_argument(
        "--rows", help="rows of the table (sizes for stages: comma separated)"
    )
    parser.add_argument("--directory", help=argparse.SUPPRESS)
    parser.add_argument("--no-write", action="store_true", help="print only")
    args = parser.parse_args()
    if args.part == "memory-child":
        part_memory_child(args.directory)
        return
    if args.part == "stages":
        part_stages(
            [int(n) for n in str(args.rows or "10000,30000,100000,300000").split(",")]
        )
    elif args.part == "quality":
        part_quality(int(args.rows or 300_000))
    elif args.part == "small":
        part_small(int(args.rows or 200_000))
    elif args.part == "list-indices":
        part_list_indices(int(args.rows or 300_000))
    elif args.part == "race":
        part_race(int(args.rows or 200_000))
    else:
        part_memory(int(args.rows or 300_000))
    if not args.no_write:
        write_result(
            f"j-vector-index-{args.part}",
            {"lance": lance.__version__, "steps": RESULTS},
        )


if __name__ == "__main__":
    main()
