# Memory and fragments of a writer

How the memory of a process that keeps writing one document at a time
grows, with lancedb's default caches and with the capacities this package
gave its connection at the time (64 MiB each), with the C library's allocator and with jemalloc;
how the fragments and the time of a write grow; and what an optimization
of a large table costs. The numbers of the "Memory" and "Fragments"
sections of [operations.md](../operations.md) come from here.

## What was measured

- Synthetic tables made through the package's backend: 6,000 documents,
  each with 2 chunk rows of 384 dimensions, optimized once.
- 800 jobs, each a permission change of one document: the package's
  `apply` on the documents table and the same update on the chunks
  table, as the worker does for one permission change. The resident
  memory (RSS) was read at 0, 100, 200, 400 and 800 jobs, two seconds
  after a batch of 50 jobs, then after an optimization of the documents
  table. The chunks table was optimized once on the way.
- Four runs: lancedb's default session (no cache limits) or a session
  with 64 MiB of index details and 64 MiB of metadata (the capacities the
  package used at the time), each with glibc's allocator and with jemalloc preloaded.
- The cost of one optimization of a 100,000-row documents table (one
  large fragment) after 3, 10 and 30 small fragments were added by single
  writes: with the worker's rule (compact when there is more than one
  fragment) and, for comparison, with a threshold of 20 fragments.

## Environment

- lancedb 0.41.0, pylance 14.0.2, Python 3.13.18, x86_64, a local disk.
  Each run in its own process, limited to 4 GiB of memory without swap.
  Synthetic data only.
- Run on 2026-11-19 with the package's code of that day; the probe gave
  the connection the capacities, which the package now sets itself. The
  probe script is not part of this repository.
- Raw output, one JSON object per step: the four runs in
  `raw/writer-memory-*-lancedb-0.41.0+pylance-14.0.2.jsonl` (named
  `default` or `bounded` for the session, `glibc` or `jemalloc` for the
  allocator; `k_target` is the number of jobs, `rss_2s_after_kib` the
  resident memory, `job_seconds_p50` the median time of one job), and the
  optimizations in
  `raw/writer-optimize-cost-lancedb-0.41.0+pylance-14.0.2.jsonl`
  (`policy`: `compact_above_1` is the worker's rule, `default_20` the
  threshold of 20). `shape` is always `ours`: the tables and writes as
  this package makes them.

## Result

Resident memory (MiB) after a number of jobs:

| Session | Allocator | 0 | 400 | 800 | After the optimization |
|---|---|---|---|---|---|
| default | glibc | 1,166 | 1,721 | 2,318 | 2,615 |
| default | jemalloc | 1,105 | 1,115 | 1,620 | 1,766 |
| 64 + 64 MiB | glibc | 1,158 | 1,607 | 1,472 | 1,599 |
| 64 + 64 MiB | jemalloc | 1,220 | 1,026 | 923 | 1,087 |

- With the default session the memory kept growing (about 1.13 GiB over
  800 jobs) and the optimization did not give it back. With the package's
  capacities it stayed near 1.5 GiB (glibc) or near 1 GiB (jemalloc).
- The first step includes loading the tables and their indexes.

Fragments and the time of one job (default session, glibc):

| Jobs | Fragments of the documents table | One job, median |
|---|---|---|
| 0 | 12 | 50 ms |
| 100 | 112 | 62 ms |
| 200 | 209 | 99 ms |
| 400 | 397 | 155 ms |
| 800 | 761 | 263 ms |
| after the optimization | 2 | 95 ms |

The documents table gained nearly one fragment per job. The other three runs
show the same fragments and a median of 171 to 237 ms at 800 jobs.

One optimization of a 100,000-row table (seconds):

| Small fragments added | The worker's rule (more than one) | Threshold of 20 |
|---|---|---|
| 3 | 0.041, 4 to 2 fragments | 0.032, not compacted (4) |
| 10 | 0.053, 11 to 2 fragments | 0.046, not compacted (11) |
| 30 | 0.058, 31 to 2 fragments | 0.064, 31 to 2 fragments |

## Not checked

- Real text, other models, searches in the same process, and processes
  that only read.
- Other sizes of tables and of the caches; container file systems.
- How many small fragments stay after many optimizations in a row.
