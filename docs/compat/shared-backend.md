# Shared backend spike (C1)

Whether one LanceDB connection and its table handles can be shared by all
threads of a Zope process, checked before the shared backend is built. The
items and their pass criteria were fixed before the run; the probe is
`probes/b_shared_backend.py`. Raw results (package versions only, no paths)
are in `raw/shared-backend-*.json`.

## Shape under test

One connection per process and, per table, a write handle and a read handle
held in module variables. The read handle stays at the version it opened; to
take in a new version, a new handle is opened from the same connection and
replaces the variable ("swap"). A search takes the reference once and reads
only that handle.

## Environment and data

- CI image (`buildpack-deps:trixie`, pinned by digest), x86_64, Python 3.13.5,
  lancedb 0.41.0, pylance 14.0.2, pyarrow 26.0.1. No memory limit on the
  container, no `MALLOC_*` variables. Other, unrelated containers were
  running on the host.
- 100,000 synthetic rows (fixed seed) with the columns of the documents
  table. Bodies mix Japanese and English, 1,500 to 2,500 characters. Indexes:
  B-tree on `uid`, label list on the ACL, ICU full-text on `body`, 3-gram
  full-text on `title`.
- 40 queries (20 on the body, 20 on the title), each with an ACL token and a
  date prefilter and a known expected set of 1 to 40 rows; results are
  compared as sets.
- Writer load (B1, B3, B7): one thread writes 50 rows with `merge_insert`
  200 times and swaps the read handle after each write. In B3, 50 of the
  writes happen before search 2,000 and 150 between searches 2,000 and
  8,000.
- Each item runs in its own process on a fresh copy of the data set; memory
  is measured in a new process per run, three runs per form.
- Before the recorded runs, the probe was tried on 3,000 rows outside the
  container; those trials are not part of the results.

## Results (2026-11-17)

Main run: probe at commit `3ae8a90`. B4 (a') was run again on its own at
`6babfb3`, after its criteria were approved (the main run started before
that and its B4 (a') counts as a trial only).

| Item | Criterion | Result |
|---|---|---|
| B1 sharing across threads | 16 threads x 500 searches under the writer load: no exception, every result matches, done within 15 minutes | pass: 8,000 searches, 0 errors, 36 s |
| B2 taking in new versions | (a) a row written in the process is visible after the swap, 200 of 200; (b) a row written by another process is visible after the swap and the version matches, 200 of 200; swap p95 at most 200 ms | pass: (a) 200/200; (b) 200/200, version 200/200 (before the swap: 0/200, recorded only); swap p95 1 ms over 400 swaps |
| B3 memory | shared form (i): increase at most 512 MiB; growth from search 2,000 to 8,000 at most 64 MiB; not more than the control (ii) that reopens per search; at most 2 live read handles | **fail**: (i) increase 667, 764, 755 MiB; growth 275, 375, 378 MiB. (ii) 890, 900, 994 MiB, so (i) stays below the control. One live read handle at the end. (iii) 4 threads: 594 to 640 MiB (recorded only) |
| B3 read again under the revised budget (no new run) | shared form (i): increase at most 900 MiB; growth from search 2,000 to 8,000 at most 512 MiB; not more than the control (ii); at most 2 live read handles | **not accepted as evidence**: the first run's values (increase 764 MiB at most, growth 275 to 378 MiB, control 994 MiB) were read against a budget set after seeing them; the revised budget needs a run of its own (below) |
| B3, formal run under the revised budget (budget and conditions fixed before the run; the control measured again in the same run) | shared form (i): the largest increase of 3 runs at most 900 MiB; each run's growth from search 2,000 to 8,000 at most 512 MiB; the largest increase not more than the control's (ii); at most 2 live read handles | **pass**: (i) increase 714, 864, 719 MiB; growth 347, 443, 329 MiB; 1 live read handle; no errors. (ii) 968, 933, 1,009 MiB (growth 533, 456, 578). (iii) 633, 687, 583 MiB (recorded only) |
| B3 again, caches limited (index 128 MiB, metadata 64 MiB) | as B3 | **fail**: increase 724, 825, 781 MiB; growth 334, 407, 413 MiB |
| B3 again, form (q): the shared read handle is advanced in place, a search runs again once if its version moved | as B3 | **fail**: increase 745, 841, 755 MiB; growth 355, 451, 358 MiB; 2,466 to 2,918 searches ran again per run |
| B4 (a) fork after opening, child reopens (original criterion) | child and parent 100 of 100 searches, child done within 60 s | **fail**: the child hung. In a trial before the run (3,000 rows, outside the container, not recorded), 3 of 10 forked children hung or ended without a result |
| B4 (a') fork after opening, child refuses (criterion after B4 (a)) | 10 forks: each child gets the fork refusal on 100 of 100 calls and ends within 60 s; the parent's 100 searches all match | pass: 10/10 forks, 100/100 refusals each, children done in 0.6 s, parent 100/100 each time |
| B4 (b) nothing opens at import | importing the probe module opens no connection | pass |
| B5 maintenance through another handle | after index, compaction and cleanup through a pylance dataset (same process and another process), the swapped read handle is at the latest version, with no unindexed rows and all 40 results matching | pass (both) |
| B6 vanished files of an open version | 20 rounds: a handle pinned at version v, another process rewrites rows, compacts, merges index segments and cleans up with zero retention; searches on the pinned handle either match or fail as vanished and match after one retry | pass: 800 vanished-file errors observed, 0 wrong results, 0 second failures. The files that vanished were mainly index files: in the first round, none of the removed files was a data file of the pinned version. The error is a `RuntimeError` reading `lance error: Not found: <path>` |
| B7 one version per search | 4 reads through one handle reference under the writer load, 16 x 500: all 4 read the same version, results match, no retries | pass: 8,000/8,000 |

## What this means

- Sharing one connection across threads, swapping read handles, and pinning
  one version per search work as planned (B1, B2, B5, B6, B7).
- Memory: every form grows by several hundred MiB under the writer load
  (50 writes before search 2,000, 150 more before search 8,000, 200 in
  all): the shared form, the shared form with limited caches, and form (q)
  alike; reopening per search (the control) grows more. The original
  budget was not met. The maintainers kept the shared form (p) without
  cache limits and revised the budget; the formal run under the revised
  budget passes (largest increase 864 MiB, growth up to 443 MiB). The
  margin is small: 35.5 MiB below the budget (864.5 of 900 MiB), less than
  the spread between runs of the same form (about 150 MiB, from 714.2 to
  864.5 MiB). Another run may exceed it.
- The raw result of the formal run (`raw/shared-backend-B3-formal-*.json`)
  says `"B3": "fail"` in its `verdicts`: the probe's summary applies the
  original budget (512 MiB). The pass above reads the same values against
  the revised budget. Where the growth comes from (state kept per table
  version, or memory the allocator does not return) was not determined.
- In operation: the memory of a searching process grows while the writer
  adds versions. Processes that run for a long time should be restarted
  from time to time.
- LanceDB must not be used in a process forked after it was opened: the
  child hung or failed (B4 (a)), most likely because LanceDB's runtime does
  not carry over a fork (not verified). Forking after opening LanceDB is not
  supported; a forked child refuses to open the backend.

## Not checked

- Shared file systems (a separate probe).
- More than one writer, and tables larger than 100,000 rows.
