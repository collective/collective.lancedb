"""Probe L: the memory of a writer with 64 MiB or 256 MiB for index details.

``docs/compat/writer-memory.md`` measured a writer that keeps writing one
permission change at a time, with lancedb's default caches and with
64 MiB for index details and 64 MiB for metadata. This probe measures the
same kind of writer with ``64+64`` and with ``256+64`` (256 MiB for index
details), each with glibc's allocator and with jemalloc preloaded, in the
same script and on the same data, so that the two capacities are compared
with each other.

Data (``build``): synthetic tables made through the package's backend,
6,000 documents written in 12 batches of 500, each with 2 chunk rows of
384 dimensions; maintained once with the default policy (indexes brought
up to date; the 12 fragments of each table stay).

A run (``run``) is one process, on its own copy of the tables:

- it opens the tables through an ``EmbeddedBackend`` and reads the memory
  (0 jobs);
- jobs, one at a time: a permission change of one document, as the
  worker writes it (``apply`` with one ``FilterUpdate`` on the documents
  table, then ``update_chunk_filters`` on the chunks table);
- the memory two seconds after the job that brings the count to 50, 100,
  200, 400 and 800 jobs, with the median time of the jobs since the last
  reading and what the connection's session holds;
- the chunks table maintained once, after 600 jobs (default policy);
- after 800 jobs, the documents table maintained with the worker's rule
  (compact when more than one fragment is left), then 50 more jobs and a
  last reading two seconds after them.

    taskset -c 0-15 .venv/bin/python probes/l_writer_cache.py build <work>
    [LD_PRELOAD=<libjemalloc.so.2>] taskset -c 0-15 \\
        .venv/bin/python probes/l_writer_cache.py run <work> <cond> <alloc> <rep>
    .venv/bin/python probes/l_writer_cache.py summarize <work>

Synthetic data only. The criteria were fixed before the recorded run and
are written into the summary (``CRITERIA``).
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import statistics
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from common import RAW
from common import environment
from common import pair_label
from common import write_result

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

SEED = 20261210
DOCUMENTS = 6_000
BATCH = 500
CHUNKS_PER_DOCUMENT = 2
DIM = 384
SITE = "/plone"
BASE = "base"
WHEN = datetime(2026, 12, 1, tzinfo=UTC)
READINGS = (50, 100, 200, 400, 800)
CHUNKS_MAINTAINED_AT = 600
AFTER_OPTIMIZATION_JOBS = 50
SETTLE_SECONDS = 2.0
RETENTION_SECONDS = 300

CONDITIONS: dict[str, tuple[int, int]] = {
    "64+64": (64 * 2**20, 64 * 2**20),
    "256+64": (256 * 2**20, 64 * 2**20),
}
ALLOCATORS = ("glibc", "jemalloc")

CRITERIA = {
    "metric": (
        "for each allocator, the resident memory at 800 jobs and after the "
        "optimization, as the mean of the two runs of each capacity"
    ),
    "bounded_difference": (
        "256+64 stays within 192 MiB (the capacity it adds) above 64+64, at "
        "800 jobs and after the optimization, with both allocators"
    ),
    "no_growth": (
        "in every run of 256+64, the resident memory grows by at most 192 MiB "
        "from 400 to 800 jobs (with lancedb's defaults it grew by 597 MiB "
        "with glibc in writer-memory.md)"
    ),
    "session": "the session never holds more than its two capacities",
    "decision": (
        "all three hold: raising the index capacity to 256 MiB does not make "
        "the writer grow; otherwise it does, and the writer keeps 64 MiB"
    ),
}


def generation(n: int) -> str:
    return f"{n:016x}"


def uid(i: int) -> str:
    return f"uid-{i:05d}"


def acl(rng: random.Random) -> FilterColumns:
    return FilterColumns((f"group:{rng.randrange(20):02d}",), None, None)


def build(work: Path) -> None:
    rng = random.Random(SEED)
    nrng = np.random.default_rng(SEED)
    words = [f"word{n:04d}" for n in range(3_000)]
    backend = EmbeddedBackend(work / BASE)
    documents, chunks = documents_table_name(SITE), chunks_table_name(SITE)
    backend.ensure_table(documents)
    backend.ensure_chunks_table(chunks, DIM)
    started = time.monotonic()
    for start in range(0, DOCUMENTS, BATCH):
        records, sets = [], []
        for i in range(start, start + BATCH):
            body = " ".join(rng.choice(words) for _ in range(150))
            filters = acl(rng)
            records.append(
                DocumentRecord(
                    SITE,
                    uid(i),
                    generation(1),
                    " ".join(rng.choice(words) for _ in range(3)),
                    " ".join(rng.choice(words) for _ in range(10)),
                    body,
                    filters,
                    body_version=1,
                    body_contract=BODY_CONTRACT,
                    created=WHEN,
                    modified=WHEN,
                )
            )
            vectors = nrng.standard_normal((CHUNKS_PER_DOCUMENT, DIM))
            step = len(body) // CHUNKS_PER_DOCUMENT
            sets.append(
                ChunkSet(
                    uid(i),
                    generation(1),
                    tuple(
                        ChunkRow(
                            uid(i),
                            generation(1),
                            n,
                            n * step,
                            (n + 1) * step,
                            [float(v) for v in vectors[n]],
                            filters,
                            body_version=1,
                            body_contract=BODY_CONTRACT,
                            chunk_total=CHUNKS_PER_DOCUMENT,
                            created=WHEN,
                            modified=WHEN,
                        )
                        for n in range(CHUNKS_PER_DOCUMENT)
                    ),
                )
            )
        backend.apply(documents, WriteBatch(upserts=tuple(records), indexed_at=WHEN))
        backend.replace_chunk_sets(chunks, documents, sets)
    policy = MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
    for table in (documents, chunks):
        backend.maintain(table, policy)
    facts = {
        "documents": backend.count_rows(documents),
        "chunks": backend.count_chunks(chunks),
        "fragments": {
            "documents": backend.fragment_count(documents),
            "chunks": backend.fragment_count(chunks),
        },
        "unindexed_documents": backend.unindexed_rows(documents),
        "build_seconds": round(time.monotonic() - started, 1),
    }
    backend.close()
    (work / "build.json").write_text(json.dumps(facts, indent=2) + "\n")
    print(json.dumps(facts, indent=2))


def memory() -> dict[str, int]:
    found = {}
    for line in Path("/proc/self/status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in ("VmRSS", "RssAnon", "RssFile", "VmHWM"):
            found[name] = int(value.split()[0])
    return found


def jemalloc_loaded() -> bool:
    return "jemalloc" in Path("/proc/self/maps").read_text()


def run(work: Path, condition: str, allocator: str, rep: int) -> None:
    if (allocator == "jemalloc") != jemalloc_loaded():
        raise SystemExit(f"allocator {allocator} asked, jemalloc_loaded differs")
    index_bytes, metadata_bytes = CONDITIONS[condition]
    embedded.INDEX_CACHE_BYTES = index_bytes
    embedded.METADATA_CACHE_BYTES = metadata_bytes
    label = f"{condition}-{allocator}-{rep}"
    copy = work / f"run-{label}"
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(work / BASE, copy)
    rng = random.Random(SEED + rep)
    documents, chunks = documents_table_name(SITE), chunks_table_name(SITE)
    backend = EmbeddedBackend(copy)
    backend.count_rows(documents)
    backend.count_chunks(chunks)
    record: dict[str, Any] = {
        "condition": condition,
        "allocator": allocator,
        "rep": rep,
        "jemalloc_loaded": jemalloc_loaded(),
        "readings": [],
    }
    session = backend.session

    def reading(phase: str, jobs: int, times: list[float]) -> None:
        time.sleep(SETTLE_SECONDS)
        record["readings"].append(
            {
                "phase": phase,
                "jobs": jobs,
                "memory_kib": memory(),
                "job_seconds_p50": round(statistics.median(times), 4)
                if times
                else None,
                "session_bytes": session.size_bytes,
                "session_items": session.approx_num_items,
                "fragments": {
                    "documents": backend.fragment_count(documents),
                    "chunks": backend.fragment_count(chunks),
                },
            }
        )
        print(json.dumps(record["readings"][-1]), flush=True)

    counter = 1

    def job() -> float:
        nonlocal counter
        counter += 1
        update = FilterUpdate(
            SITE, uid(rng.randrange(DOCUMENTS)), generation(counter), acl(rng)
        )
        started = time.perf_counter()
        backend.apply(
            documents,
            WriteBatch(filter_updates=(update,), indexed_at=datetime.now(UTC)),
        )
        backend.update_chunk_filters(chunks, [update])
        return time.perf_counter() - started

    reading("grow", 0, [])
    done = 0
    times: list[float] = []
    for target in READINGS:
        while done < target:
            times.append(job())
            done += 1
            if done == CHUNKS_MAINTAINED_AT:
                started = time.perf_counter()
                backend.maintain(
                    chunks, MaintenancePolicy(retention_seconds=RETENTION_SECONDS)
                )
                record["chunks_maintain_seconds"] = round(
                    time.perf_counter() - started, 3
                )
        reading("grow", done, times)
        times = []
    started = time.perf_counter()
    backend.maintain(
        documents,
        MaintenancePolicy(
            retention_seconds=RETENTION_SECONDS, compact_fragments_above=1
        ),
    )
    record["documents_maintain_seconds"] = round(time.perf_counter() - started, 3)
    for _ in range(AFTER_OPTIMIZATION_JOBS):
        times.append(job())
    reading("after_optimization", done + AFTER_OPTIMIZATION_JOBS, times)
    backend.close()
    shutil.rmtree(copy, ignore_errors=True)
    with (work / "runs.jsonl").open("a") as stream:
        stream.write(json.dumps(record) + "\n")


def summarize(work: Path) -> None:
    runs = [json.loads(line) for line in (work / "runs.jsonl").read_text().splitlines()]
    mib = 1024

    def rss(run: dict[str, Any], phase: str, jobs: int | None = None) -> float:
        for item in run["readings"]:
            if item["phase"] == phase and (jobs is None or item["jobs"] == jobs):
                return item["memory_kib"]["VmRSS"] / mib
        raise KeyError((phase, jobs))

    table: dict[str, Any] = {}
    for allocator in ALLOCATORS:
        for condition in CONDITIONS:
            mine = [
                run
                for run in runs
                if run["condition"] == condition and run["allocator"] == allocator
            ]
            table[f"{condition}/{allocator}"] = {
                "runs": len(mine),
                "rss_800_mib": [round(rss(run, "grow", 800)) for run in mine],
                "rss_after_optimization_mib": [
                    round(rss(run, "after_optimization")) for run in mine
                ],
                "growth_400_to_800_mib": [
                    round(rss(run, "grow", 800) - rss(run, "grow", 400)) for run in mine
                ],
                "largest_session_bytes": max(
                    item["session_bytes"] for run in mine for item in run["readings"]
                ),
            }

    def mean(values: list[int]) -> float:
        return statistics.mean(values)

    checks: dict[str, bool] = {}
    for allocator in ALLOCATORS:
        low, high = table[f"64+64/{allocator}"], table[f"256+64/{allocator}"]
        for key in ("rss_800_mib", "rss_after_optimization_mib"):
            checks[f"bounded_difference/{allocator}/{key}"] = (
                mean(high[key]) - mean(low[key]) <= 192
            )
        checks[f"no_growth/{allocator}"] = all(
            value <= 192 for value in high["growth_400_to_800_mib"]
        )
    for name, (index_bytes, metadata_bytes) in CONDITIONS.items():
        for allocator in ALLOCATORS:
            checks[f"session/{name}/{allocator}"] = (
                table[f"{name}/{allocator}"]["largest_session_bytes"]
                <= index_bytes + metadata_bytes
            )
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / f"l-writer-cache-runs-{pair_label()}.jsonl").write_text(
        (work / "runs.jsonl").read_text()
    )
    write_result(
        "l-writer-cache",
        {
            "criteria": CRITERIA,
            "data": json.loads((work / "build.json").read_text()),
            "summary": table,
            "checks": checks,
            "decision": "raise" if all(checks.values()) else "keep",
            "order": [
                f"{run['condition']}/{run['allocator']}#{run['rep']}" for run in runs
            ],
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build").add_argument("work", type=Path)
    one = sub.add_parser("run")
    one.add_argument("work", type=Path)
    one.add_argument("condition", choices=sorted(CONDITIONS))
    one.add_argument("allocator", choices=ALLOCATORS)
    one.add_argument("rep", type=int)
    sub.add_parser("summarize").add_argument("work", type=Path)
    options = parser.parse_args()
    if options.command == "build":
        options.work.mkdir(parents=True, exist_ok=True)
        build(options.work)
    elif options.command == "run":
        run(options.work, options.condition, options.allocator, options.rep)
    else:
        summarize(options.work)
        print(json.dumps(environment()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
