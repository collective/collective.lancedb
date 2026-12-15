"""Probe K: search times and memory with three capacities of the
connection's caches.

When this probe was written, the package gave its LanceDB connection
64 MiB for index details and 64 MiB for metadata (``INDEX_CACHE_BYTES``,
``METADATA_CACHE_BYTES`` in ``backend/embedded.py``). This probe asks
whether these capacities make searches slower than larger ones, on a
synthetic site of 100,000 documents. Three conditions, everything else equal:

- ``64+64``: the package's capacities at the time;
- ``256+64``: 256 MiB for index details, 64 MiB for metadata;
- ``default``: lancedb's own defaults (no capacity passed).

Searches go through the package's code, on a ``ReadOnlyBackend`` as a
reader process opens it:

- ``keyword``: ``match_uids`` with the predicate of the index path, as the
  catalog's ``SearchableText`` index asks it (every match is enumerated);
- ``vector``: ``rank_candidates`` in mode vector (the nearest chunks, up to
  three rounds, the final authorization with a stand-in catalog);
- ``hybrid``: ``rank_candidates`` in mode hybrid (both sides, fused).

The query vectors come from a stand-in model: no embedding is timed.

Each run is one process for one condition. It measures, in this order:

1. ``warm``: one backend; every query once to warm up, then five passes of
   every query, mode after mode within a pass; the resident and anonymous
   memory before the first search and after the last; what the
   connection's session holds.
2. ``reopen``: for each mode, ten times: a new backend, its first search
   (the tables' handles are opened by it, as after a restart or a new
   connection) and the same search again; then the backend is closed.
   One query per mode (``reopen_text``).

The kernel's page cache is not dropped between runs: "reopen" is a new
connection on files the system has read before, not a cold disk.

    taskset -c 0-15 .venv/bin/python probes/k_search_cache.py build <work>
    taskset -c 0-15 .venv/bin/python probes/k_search_cache.py run <work> <cond> <rep>
    .venv/bin/python probes/k_search_cache.py summarize <work>

Synthetic data only. The criteria were fixed before the recorded run and
are written into the summary (``CRITERIA``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import statistics
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from common import RAW
from common import environment
from common import pair_label
from common import write_result

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.acl import index_predicate
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.syntax import parse_catalog_text
from collective.lancedb.vector.service import rank_candidates

SEED = 20261209
#: 100,000 in the recorded run; smaller only to try the probe out.
DOCUMENTS = int(os.environ.get("K_DOCUMENTS", "100000"))
BATCH = 2_000
DIM = 384
CENTERS = 200
SITE = "/plone"
DB = "db"
WHEN = datetime(2026, 12, 1, tzinfo=UTC)
GROUPS = 20
#: The searcher's tokens.
SEARCHER = ("Anonymous", "group:03")
#: Documents holding each word of a class: 5 words per class.
WORD_CLASSES = (20, 200, 2_000, 10_000)
WORDS_PER_CLASS = 5
#: Two-word queries (both words required), from the two larger classes.
PAIRS = 5
VECTOR_SENTENCES = 25
PASSES = 5
REOPENS = 10
MODES = ("keyword", "vector", "hybrid")

CONDITIONS: dict[str, tuple[int | None, int | None]] = {
    "64+64": (64 * 2**20, 64 * 2**20),
    "256+64": (256 * 2**20, 64 * 2**20),
    # None: the argument is passed as None, and lancedb uses its default.
    "default": (None, None),
}

CRITERIA = {
    "metric": (
        "for each mode and phase (warm, reopen-first), the median over the "
        "three runs of each run's p50 and p95"
    ),
    "slower": (
        "a condition is slower than default in a mode and phase when its "
        "median p95 exceeds default's by more than 10% and by more than 2 ms, "
        "and by more than the spread (largest minus smallest) of default's "
        "three run p95s"
    ),
    "keep": "64+64 is slower than default in no mode and no phase",
    "raise": (
        "64+64 is slower in some mode or phase, and 256+64 is slower in none: "
        "raise the index capacity, weighed against the memory it adds"
    ),
    "configurable": (
        "both 64+64 and 256+64 are slower in some mode or phase: make the "
        "capacities settings, keep the bounded default for the writer"
    ),
    "results": "every condition returns the same results for every query",
}


# -- data ---------------------------------------------------------------------


def vocabulary(rng: random.Random) -> list[str]:
    syllables = [c + v for c in "bdfgklmnprstvz" for v in "aeiou"]
    words: set[str] = set()
    while len(words) < 3_000:
        words.add("".join(rng.choice(syllables) for _ in range(rng.randint(2, 4))))
    return sorted(words)


def query_words() -> list[list[str]]:
    return [[f"zq{size}w{n}x" for n in range(WORDS_PER_CLASS)] for size in WORD_CLASSES]


def keyword_queries() -> list[str]:
    classes = query_words()
    singles = [word for words in classes for word in words]
    pairs = [f"{classes[2][n]} {classes[3][n]}" for n in range(PAIRS)]
    return singles + pairs


def vector_sentences() -> list[str]:
    return [f"a question about topic number {n}" for n in range(VECTOR_SENTENCES)]


def centers() -> np.ndarray:
    found = np.random.default_rng(SEED).standard_normal((CENTERS, DIM))
    return (found / np.linalg.norm(found, axis=1, keepdims=True)).astype(np.float32)


class Model:
    """Stand-in for the embedding model: a text picks a center, with noise
    of its own. The same text gives the same vector."""

    def __init__(self) -> None:
        self.centers = centers()

    def embed_query(self, text: str) -> list[float]:
        digest = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
        rng = np.random.default_rng(digest)
        vector = self.centers[digest % CENTERS] + 0.3 * rng.standard_normal(DIM)
        return [float(v) for v in vector / np.linalg.norm(vector)]


class Catalog:
    """Stand-in for the restricted catalog: every uid asked is allowed."""

    def allow_inactive(self, query: Any) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [SimpleNamespace(UID=uid) for uid in query["UID"]]


def generation(n: int) -> str:
    return f"{n:016x}"


def uid(i: int) -> str:
    return f"uid-{i:06d}"


def build(work: Path) -> None:
    rng = random.Random(SEED)
    nrng = np.random.default_rng(SEED + 1)
    vocab = vocabulary(rng)
    holders: dict[int, list[str]] = {}
    for size, words in zip(WORD_CLASSES, query_words(), strict=True):
        for word in words:
            for i in rng.sample(range(DOCUMENTS), size):
                holders.setdefault(i, []).append(word)
    middles = centers()
    backend = EmbeddedBackend(work / DB)
    documents, chunks = documents_table_name(SITE), chunks_table_name(SITE)
    backend.ensure_table(documents)
    backend.ensure_chunks_table(chunks, DIM)
    started = time.monotonic()
    for start in range(0, DOCUMENTS, BATCH):
        records = []
        sets = []
        for i in range(start, min(start + BATCH, DOCUMENTS)):
            words = [rng.choice(vocab) for _ in range(rng.randint(80, 120))]
            for word in holders.get(i, []):
                words.insert(rng.randrange(len(words) + 1), word)
            body = " ".join(words)
            acl = (
                ("Anonymous",)
                if rng.random() < 0.7
                else (f"group:{rng.randrange(GROUPS):02d}",)
            )
            filters = FilterColumns(acl, None, None)
            records.append(
                DocumentRecord(
                    SITE,
                    uid(i),
                    generation(1),
                    " ".join(rng.choice(vocab) for _ in range(3)),
                    " ".join(rng.choice(vocab) for _ in range(10)),
                    body,
                    filters,
                    body_version=1,
                    body_contract=BODY_CONTRACT,
                    created=WHEN,
                    modified=WHEN,
                )
            )
            total = rng.randint(1, 3)
            middle = middles[rng.randrange(CENTERS)]
            vectors = middle + 0.3 * nrng.standard_normal((total, DIM))
            vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
            step = len(body) // total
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
                            chunk_total=total,
                            created=WHEN,
                            modified=WHEN,
                        )
                        for n in range(total)
                    ),
                )
            )
        backend.apply(documents, WriteBatch(upserts=tuple(records), indexed_at=WHEN))
        backend.replace_chunk_sets(chunks, documents, sets)
        print(f"{start + len(records)} documents, {time.monotonic() - started:.0f} s")
    policy = MaintenancePolicy(
        retention_seconds=0, allow_zero_retention=True, compact_fragments_above=1
    )
    for table in (documents, chunks):
        backend.maintain(table, policy)
    index = backend.build_vector_index(chunks)
    for table in (documents, chunks):
        backend.maintain(table, policy)
    facts = {
        "documents": backend.count_rows(documents),
        "chunks": backend.count_chunks(chunks),
        "vector_index": index,
        "unindexed_documents": backend.unindexed_rows(documents),
        "unindexed_chunks": backend.unindexed_rows(chunks),
        "fragments": {
            "documents": backend.fragment_count(documents),
            "chunks": backend.fragment_count(chunks),
        },
        "bytes_on_disk": sum(
            path.stat().st_size for path in (work / DB).rglob("*") if path.is_file()
        ),
        "build_seconds": round(time.monotonic() - started, 1),
    }
    backend.close()
    (work / "build.json").write_text(json.dumps(facts, indent=2) + "\n")
    print(json.dumps(facts, indent=2))


# -- measurement --------------------------------------------------------------


def memory() -> dict[str, int]:
    found = {}
    for line in Path("/proc/self/status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in ("VmRSS", "RssAnon", "RssFile", "VmHWM"):
            found[name] = int(value.split()[0])
    return found


class Searcher:
    def __init__(self, work: Path) -> None:
        self.backend = ReadOnlyBackend(work / DB)
        self.documents = documents_table_name(SITE)
        self.chunks = chunks_table_name(SITE)
        self.tokens = Tokens(SEARCHER)
        self.current = CurrentVersions(
            versions={uid(i): 1 for i in range(DOCUMENTS)}, contract=BODY_CONTRACT
        )
        self.model = Model()
        self.authorizer = FinalAuthorizer(Catalog())

    def keyword(self, text: str) -> list[str]:
        result = self.backend.match_uids(
            self.documents,
            index_predicate(SITE, self.tokens),
            parse_catalog_text(text).node,
            current=self.current,
        )
        if not result.complete:
            raise RuntimeError(f"incomplete keyword result: {result.reason}")
        return sorted(result.ranks)

    def ranked(self, mode: str, text: str) -> list[str]:
        ranked = rank_candidates(
            self.backend,
            self.authorizer,
            documents=self.documents,
            chunks=self.chunks,
            site_id=SITE,
            tokens=self.tokens,
            mode=mode,
            node=parse_catalog_text(text).node if mode == "hybrid" else None,
            text=text if mode == "vector" else None,
            filters={},
            provider=self.model,
            current=self.current,
        )
        return [hit.uid for hit in ranked.hits]

    def search(self, mode: str, text: str) -> tuple[float, list[str]]:
        started = time.perf_counter()
        found = self.keyword(text) if mode == "keyword" else self.ranked(mode, text)
        return time.perf_counter() - started, found

    def close(self) -> None:
        self.backend.close()


def texts(mode: str) -> list[str]:
    return vector_sentences() if mode == "vector" else keyword_queries()


def reopen_text(mode: str) -> str:
    """The query of the reopen phase: for keyword and hybrid, a word of
    2,000 documents."""
    return texts(mode)[0 if mode == "vector" else 2 * WORDS_PER_CLASS]


def digest(uids: list[str]) -> str:
    return hashlib.sha256("\n".join(uids).encode()).hexdigest()[:16]


def run(work: Path, condition: str, rep: int) -> None:
    index_bytes, metadata_bytes = CONDITIONS[condition]
    embedded.INDEX_CACHE_BYTES = index_bytes  # type: ignore[assignment]
    embedded.METADATA_CACHE_BYTES = metadata_bytes  # type: ignore[assignment]
    record: dict[str, Any] = {"condition": condition, "rep": rep}
    record["memory_start"] = memory()

    searcher = Searcher(work)
    record["memory_before_search"] = memory()
    results: dict[str, dict[str, str]] = {mode: {} for mode in MODES}
    counts: dict[str, dict[str, int]] = {mode: {} for mode in MODES}
    for mode in MODES:
        for text in texts(mode):
            _, found = searcher.search(mode, text)
            results[mode][text] = digest(found)
            counts[mode][text] = len(found)
    record["memory_after_warmup"] = memory()
    warm: dict[str, list[float]] = {mode: [] for mode in MODES}
    for _ in range(PASSES):
        for mode in MODES:
            for text in texts(mode):
                seconds, found = searcher.search(mode, text)
                warm[mode].append(seconds)
                if digest(found) != results[mode][text]:
                    raise RuntimeError(f"{mode} {text!r} changed between searches")
    record["memory_after_warm"] = memory()
    session = searcher.backend.session
    record["session"] = {
        "size_bytes": session.size_bytes,
        "approx_num_items": session.approx_num_items,
    }
    searcher.close()
    record["warm_seconds"] = warm
    record["results"] = results
    record["result_counts"] = counts

    reopen: dict[str, dict[str, list[float]]] = {
        mode: {"first": [], "second": []} for mode in MODES
    }
    for mode in MODES:
        # One query, asked twice: the second search differs from the first
        # only by what the first left in the caches.
        text = reopen_text(mode)
        for _ in range(REOPENS):
            fresh = Searcher(work)
            first, _ = fresh.search(mode, text)
            second, _ = fresh.search(mode, text)
            fresh.close()
            reopen[mode]["first"].append(first)
            reopen[mode]["second"].append(second)
    record["reopen_seconds"] = reopen
    record["memory_end"] = memory()
    with (work / "runs.jsonl").open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    print(
        json.dumps(
            {
                "condition": condition,
                "rep": rep,
                "warm_p95_ms": {m: round(p95(warm[m]) * 1000, 1) for m in MODES},
                "session": record["session"],
                "rss_kib": record["memory_after_warm"]["VmRSS"],
            }
        )
    )


# -- summary ------------------------------------------------------------------


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def p50(values: list[float]) -> float:
    return statistics.median(values)


def summarize(work: Path) -> None:
    runs = [json.loads(line) for line in (work / "runs.jsonl").read_text().splitlines()]
    build_facts = json.loads((work / "build.json").read_text())
    phases = {
        "warm": lambda run, mode: run["warm_seconds"][mode],
        "reopen_first": lambda run, mode: run["reopen_seconds"][mode]["first"],
        "reopen_second": lambda run, mode: run["reopen_seconds"][mode]["second"],
    }
    table: dict[str, Any] = {}
    for condition in CONDITIONS:
        mine = [run for run in runs if run["condition"] == condition]
        entry: dict[str, Any] = {"runs": len(mine)}
        for phase, values in phases.items():
            for mode in MODES:
                run_p50 = [p50(values(run, mode)) * 1000 for run in mine]
                run_p95 = [p95(values(run, mode)) * 1000 for run in mine]
                entry[f"{phase}.{mode}"] = {
                    "p50_ms": round(statistics.median(run_p50), 2),
                    "p95_ms": round(statistics.median(run_p95), 2),
                    "run_p95_ms": [round(v, 2) for v in run_p95],
                }
        for point in ("memory_before_search", "memory_after_warm", "memory_end"):
            entry[point] = {
                key: int(statistics.median(run[point][key] for run in mine))
                for key in ("VmRSS", "RssAnon", "VmHWM")
            }
        entry["session_size_bytes"] = [run["session"]["size_bytes"] for run in mine]
        entry["session_items"] = [run["session"]["approx_num_items"] for run in mine]
        table[condition] = entry

    def slower(condition: str, key: str) -> bool:
        base = table["default"][key]
        spread = max(base["run_p95_ms"]) - min(base["run_p95_ms"])
        excess = table[condition][key]["p95_ms"] - base["p95_ms"]
        return excess > 0.10 * base["p95_ms"] and excess > 2.0 and excess > spread

    keys = [f"{phase}.{mode}" for phase in ("warm", "reopen_first") for mode in MODES]
    verdict = {
        condition: [key for key in keys if slower(condition, key)]
        for condition in ("64+64", "256+64")
    }
    if not verdict["64+64"]:
        decision = "keep"
    elif not verdict["256+64"]:
        decision = "raise"
    else:
        decision = "configurable"
    same = all(run["results"] == runs[0]["results"] for run in runs)
    # Every run as it was recorded, its samples included.
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / f"k-search-cache-runs-{pair_label()}.jsonl").write_text(
        (work / "runs.jsonl").read_text()
    )
    write_result(
        "k-search-cache",
        {
            "criteria": CRITERIA,
            "conditions": {
                name: {"index_cache_bytes": i, "metadata_cache_bytes": m}
                for name, (i, m) in CONDITIONS.items()
            },
            "data": build_facts,
            "summary": table,
            "slower_than_default": verdict,
            "decision": decision,
            "same_results_in_every_run": same,
            "order": [f"{run['condition']}#{run['rep']}" for run in runs],
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build").add_argument("work", type=Path)
    one = sub.add_parser("run")
    one.add_argument("work", type=Path)
    one.add_argument("condition", choices=sorted(CONDITIONS))
    one.add_argument("rep", type=int)
    sub.add_parser("summarize").add_argument("work", type=Path)
    options = parser.parse_args()
    if options.command == "build":
        options.work.mkdir(parents=True, exist_ok=True)
        build(options.work)
    elif options.command == "run":
        run(options.work, options.condition, options.rep)
    else:
        summarize(options.work)
        print(json.dumps(environment()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
