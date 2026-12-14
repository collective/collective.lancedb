# Memory of a writer with 64 MiB or 256 MiB for index details

Whether giving the connection 256 MiB for index details instead of 64 MiB
makes a writer that keeps writing one document at a time grow. The search
probe ([search-cache.md](search-cache.md)) found vector search slower
with 64 MiB on a site of 100,000 documents; this is the writer's side of
that choice. The capacity for metadata is 64 MiB in both conditions.

## What was measured

- Synthetic tables made through the package's backend: 6,000 documents
  written in 12 batches of 500, each with 2 chunk rows of 384 dimensions,
  maintained once with the default policy (12 fragments in each table, no
  unindexed rows).
- Each run is one process on its own copy of the tables, with an
  `EmbeddedBackend`:
  - jobs, one at a time: a permission change of one document, as the
    worker writes it (`apply` with one filter update on the documents
    table, then `update_chunk_filters` on the chunks table);
  - the memory two seconds after the job that brings the count to 50,
    100, 200, 400 and 800 jobs, with the median time of the jobs since the
    reading before and what the connection's session holds;
  - the chunks table maintained once, after 600 jobs (default policy);
  - after 800 jobs, the documents table maintained with the worker's rule
    (compact when more than one fragment is left), then 50 more jobs and a
    last reading.
- Four combinations: `64+64` or `256+64`, with glibc's allocator or with
  jemalloc preloaded; two runs each, in the order 64+64/glibc,
  256+64/glibc, 64+64/jemalloc, 256+64/jemalloc, 256+64/jemalloc,
  64+64/jemalloc, 256+64/glibc, 64+64/glibc.
- The measurement of [writer-memory.md](writer-memory.md) was made with a
  script that is not part of this repository. This probe follows its
  description but is not the same script, and its tables are made in a
  separate process: its numbers are compared with each other, not with
  those of that page.

## Criteria (fixed before the run)

- Measure: for each allocator, the resident memory at 800 jobs and after
  the optimization, the mean of the two runs of each capacity.
- Raising the index capacity is accepted for the writer when all of these
  hold:
  - `256+64` stays within 192 MiB (the capacity it adds) above `64+64`,
    at 800 jobs and after the optimization, with both allocators;
  - in every run of `256+64`, the resident memory grows by at most
    192 MiB from 400 to 800 jobs;
  - the session never holds more than its two capacities.

## Environment

- lancedb 0.41.0, pylance 14.0.2, Python 3.13, x86_64, a local disk;
  16 cores; each process limited to 3 GiB of memory without swap.
  Synthetic data only.
- Run on 2026-12-09 with `probes/l_writer_cache.py` of this repository.
- Raw output: `raw/l-writer-cache-lancedb-0.41.0+pylance-14.0.2.json`
  (the criteria, the data, the summary, the checks) and
  `raw/l-writer-cache-runs-lancedb-0.41.0+pylance-14.0.2.jsonl` (one line
  per run: every reading, the memory in KiB from `/proc/self/status`).

## Result

Resident memory (MiB) of each run:

| Capacity | Allocator | 0 jobs | 400 | 800 | After the optimization |
|---|---|---|---|---|---|
| 64+64 | glibc | 152, 152 | 698, 719 | 1,025, 1,093 | 1,105, 1,148 |
| 256+64 | glibc | 152, 152 | 704, 617 | 1,116, 1,017 | 1,202, 1,074 |
| 64+64 | jemalloc | 156, 156 | 643, 667 | 761, 782 | 954, 947 |
| 256+64 | jemalloc | 156, 156 | 671, 644 | 774, 777 | 914, 933 |

Means of the two runs, and the difference:

| Allocator | Reading | 64+64 | 256+64 | Difference |
|---|---|---|---|---|
| glibc | 800 jobs | 1,059 | 1,067 | +8 |
| glibc | after the optimization | 1,127 | 1,138 | +12 |
| jemalloc | 800 jobs | 772 | 776 | +4 |
| jemalloc | after the optimization | 951 | 924 | -27 |

- The session held at most 76.7 MB (76,723,269 bytes) with `64+64` and
  76.7 MB (76,734,907 bytes) with `256+64`; at each reading, the two
  capacities held the same within 0.4 MB. As the equal sizes suggest, the
  index details this writer used fit in 64 MiB, so the larger capacity was
  not used (the session reports one size for both caches).
- The checks: the difference stays within 192 MiB with both allocators,
  and the session never held more than its capacities. The growth from
  400 to 800 jobs exceeded 192 MiB in both runs of `256+64` with glibc
  (412 and 401 MiB); it did in both runs of `64+64` with glibc as well
  (328 and 373 MiB). With jemalloc it was 103 to 133 MiB in every run.
  By the rule fixed before the run, the decision is to keep 64 MiB.
  That rule took the growth of each run by itself, not its difference
  from `64+64`, which grew as much; the package raised the capacity to
  256 MiB anyway, on the reading below.
- The growth from 400 to 800 jobs comes with the fragments of the
  documents table (about 400 at 400 jobs, about 770 at 800), not with the
  session, which grew by 3.6 to 4.8 MB in that time in every run. The
  optimization brought the fragments to 52 and the median time of a job
  from 0.24 s to 0.09 s with glibc and from 0.15 s to 0.09 s with
  jemalloc.
- The median time of a job at 800 jobs: 0.235 to 0.237 s with glibc,
  0.150 to 0.154 s with jemalloc, the same for both capacities.

## Not checked

- A writer whose index details need more than 64 MiB (larger tables, the
  vector index, many searches in the writer's process): this workload
  never filled 64 MiB, so it does not show what the writer holds when the
  larger capacity is used. The capacity limits the cache to at most
  192 MiB more in each process; that is what the cache counts, not a limit
  on the process's memory.
- Other sizes of tables, real text and models, more runs, other machines.
