# Search times and the capacities of the caches

Whether the capacities this package gave its LanceDB connection up to
1.0.0b4 (64 MiB for index details, 64 MiB for metadata; see the "Memory"
section of [operations.md](../operations.md)) make searches slower than larger
capacities, and what they change in the memory of a process that searches.

## What was measured

- A synthetic site made through the package's backend: 100,000 documents
  (bodies of 80 to 120 made-up words, 70% readable by `Anonymous`, the
  rest by one of 20 groups) and 200,074 chunks of 384 dimensions around
  200 centers, with the package's indexes and the vector index (`IvfSq`).
  Both tables optimized: one fragment of documents, two of chunks, no
  unindexed rows; 523 MB on disk.
- Searches through the package's code on a `ReadOnlyBackend`, as a reader
  process opens it, with the tokens `Anonymous` and one group:
  - keyword: `match_uids` with the predicate of the index path, as the
    `SearchableText` index asks it; 25 queries: 20 single words held by
    20, 200, 2,000 or 10,000 documents (five words each), and 5 pairs of
    required words;
  - vector: `rank_candidates` in mode vector, 25 sentences;
  - hybrid: `rank_candidates` in mode hybrid, the 25 keyword queries.

  The query vectors come from a stand-in for the model (each text picks
  a center, with noise), and the final authorization from a stand-in
  catalog that allows every document: the times include neither an
  embedding nor a catalog search.
- Three conditions, everything else equal:
  - `64+64`: 64 MiB for index details and 64 MiB for metadata (the
    package's capacities at the time);
  - `256+64`: 256 MiB for index details, 64 MiB for metadata;
  - `default`: no capacity passed (lancedb's defaults).
- Each run is one process for one condition. Three runs per condition, in
  the order 64+64, 256+64, default, 256+64, default, 64+64, default,
  64+64, 256+64. Each run:
  - warm: one backend; every query once, then five passes over every
    query (125 searches per mode); the memory before the first search and
    after the last; what the connection's session holds
    (`size_bytes`, `approx_num_items`);
  - reopen: for each mode, ten times: a new backend, its first search
    (which opens the tables) and the same search again, then the backend
    is closed. One query per mode: a word of 2,000 documents (keyword,
    hybrid), the first sentence (vector).
- The operating system's page cache was not dropped: "reopen" is a new
  connection on files the system has read before, not a cold disk.

## Criteria (fixed before the run)

- Measure: for each mode, in the warm phase and for the first search
  after a reopen, the median over the three runs of each run's p95 (and
  p50).
- A condition is slower than `default` in a mode and phase when its p95
  exceeds `default`'s by more than 10%, by more than 2 ms, and by more
  than the spread (largest minus smallest) of `default`'s three run p95s.
- Keep 64 MiB when `64+64` is slower in no mode and phase. Raise the index
  capacity when `64+64` is slower somewhere and `256+64` nowhere, weighed
  against the memory it adds. Make the capacities settings when both are
  slower somewhere.
- Every condition must return the same results for every query.

## Environment

- lancedb 0.41.0, pylance 14.0.2, Python 3.13, x86_64, a local disk;
  16 cores; each process limited to 3 GiB of memory. Synthetic data only.
- Run on 2026-12-09 with `probes/k_search_cache.py` of this repository.
- Raw output: `raw/k-search-cache-lancedb-0.41.0+pylance-14.0.2.json`
  (the criteria, the data, the summary below, the decision of the
  criteria) and `raw/k-search-cache-runs-lancedb-0.41.0+pylance-14.0.2.jsonl`
  (one line per run, every time in seconds, the memory in KiB from
  `/proc/self/status`, a digest of each query's results).

## Result

What the connection's session held after the warm phase (three runs):

| Condition | Bytes | Entries |
|---|---|---|
| 64+64 | 66,815,039 to 67,764,216 | 149 to 152 |
| 256+64 | 80,481,343 | 192 |
| default | 80,481,343 | 192 |

With 64+64, the session was most likely at its capacity: 64 MiB is
67,108,864 bytes, it held fewer entries (149 to 152 against 192), and the
session reports one size for both caches, so this is inferred, not read.
With 256 MiB for index details, it held the same as with lancedb's
defaults: on this site, `256+64` and `default` kept the same entries.

Search times, warm (ms, median of the three runs):

| Mode | 64+64 p50 | 64+64 p95 | 256+64 p50 | 256+64 p95 | default p50 | default p95 |
|---|---|---|---|---|---|---|
| keyword | 23.8 | 51.3 | 23.3 | 52.0 | 23.7 | 53.6 |
| vector | 44.9 | 50.5 | 40.2 | 44.5 | 40.0 | 45.1 |
| hybrid | 71.0 | 103.5 | 65.7 | 96.4 | 67.0 | 95.8 |

The p95 of each run, warm (ms):

| Mode | 64+64 | 256+64 | default |
|---|---|---|---|
| keyword | 51.0, 51.3, 52.0 | 53.3, 51.8, 52.0 | 53.7, 53.6, 52.9 |
| vector | 50.2, 52.7, 50.5 | 43.7, 44.5, 45.1 | 45.7, 45.1, 44.9 |
| hybrid | 100.4, 105.5, 103.5 | 96.4, 95.7, 98.2 | 94.6, 95.8, 96.3 |

The first search after a reopen, and the same search again (ms, median of
the three runs):

| Mode | 64+64 first p95 | 256+64 first p95 | default first p95 | 64+64 again p50 | 256+64 again p50 | default again p50 |
|---|---|---|---|---|---|---|
| keyword | 31.5 | 27.5 | 29.4 | 22.3 | 21.5 | 23.5 |
| vector | 60.5 | 67.3 | 67.4 | 44.0 | 44.2 | 44.3 |
| hybrid | 92.2 | 95.3 | 93.2 | 68.9 | 69.5 | 68.4 |

Memory of the process (MiB, median of the three runs):

| Condition | Before the first search: RSS / anon | After the warm phase: RSS / anon | After the reopens: RSS / anon |
|---|---|---|---|
| 64+64 | 86 / 43 | 603 / 479 | 704 / 580 |
| 256+64 | 86 / 43 | 528 / 404 | 657 / 533 |
| default | 86 / 43 | 528 / 404 | 636 / 511 |

- By the criteria, `64+64` is slower than `default` in one place: vector
  search, warm (p95 50.5 against 45.1 ms, 12% and 5.4 ms more; the spread
  of `default` was 0.7 ms). Its p50 is 12% higher too. Hybrid search, warm,
  is 8% (7.6 ms) slower at p95: more than 2 ms and the spread, less than
  10%. Keyword search and the searches after a reopen show no difference.
- `256+64` is slower in no mode and phase. The decision of the criteria
  is to raise the index capacity. After this measurement and the
  writer's ([writer-cache.md](writer-cache.md)), the package gives
  256 MiB for index details.
- The smaller capacity did not make the process smaller: after the warm
  phase, the median of its anonymous memory was 75 MiB larger than with
  the larger capacities, and each of its three runs (467 to 505 MiB) was
  larger than every run of the other two (382 to 413 MiB).
- Every condition returned the same results for every query, in every
  run and every pass.
- Closing a backend did not give its memory back: anonymous memory grew
  by 77 to 150 MiB over the 30 reopens, in every condition and run.

## Not checked

- Other sizes of sites. The session held 80 MB with the larger
  capacities on this site; a larger site needs more, and where it reaches
  256 MiB was not measured. On a site of 20,000 documents in a trial run,
  the session held 17 MB with 64+64 (an earlier version of the probe,
  with the same warm phase).
- Which of the two caches holds what: the session reports one size for
  both.
- The writer's memory with 256 MiB for index details: measured apart, in
  [writer-cache.md](writer-cache.md).
- Real text and the real model, the catalog's searches, searches from
  several threads at once, searches while a writer writes, jemalloc, a
  cold disk, other machines.
