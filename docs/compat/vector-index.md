# The approximate index of the vectors

How the approximate index the package makes (`IvfSq`, cosine distance)
compares with comparing every chunk, on chunks-like tables of synthetic
vectors: speed, the share of the nearest results it finds, and how it
behaves with writes, maintenance and older handles. The probe is
`probes/j_vector_index.py`.

## What was measured

- Tables of normalized vectors of 384 dimensions around 200 cluster
  centres (noise 0.35). Documents have 1 to 20 chunks, all near one
  centre. Four permission groups: every row, 1% of the documents, a few
  documents (fewer rows than the search depth), and documents of 5
  centres only.
- Searched as the package searches: at least 20 partitions probed,
  refine factor 1, the permission as a prefilter; against the same search
  with the index bypassed. Ten queries fixed by a seed before the run.
- Speed at 10,000 to 300,000 rows; the share of the full scan's best 303
  chunks and 101 documents that the index finds (a result at the same
  distance as the last one counts as found), distance errors, rows
  outside the permission, short returns; then again after maintenance
  and compaction, and with the index made again.
- Ties at the boundary, a search past an index of another distance,
  writes from another connection while the index is made, the time to
  list the indexes, and the memory of making the index.

## Environment

- lancedb 0.41.0, pylance 14.0.2, x86_64, a local disk, one core,
  limited to 3 GiB of memory. Synthetic data only.
- The numbers below were taken on 2026-11-22 with the scripts the probe
  was written from, except the memory of making the index, taken with the
  probe itself (see below). The other parts of the probe were run again
  on small tables only, to check that they run to the end; those numbers
  are not given here.
- The raw output of the 2026-11-22 runs (one JSON object per step,
  milliseconds unless the key says otherwise) is in
  `raw/j-vector-index-*-lancedb-0.41.0+pylance-14.0.2.jsonl`: `speed`
  (the speed table and the index sizes), `quality` (the share found, the
  repeat, the older handle, the rows added after the index, maintenance
  and compaction), `behaviour` (ties, the L2 index, one write during the
  making), `list` (listing the indexes) and `write-race` (the ten runs of
  writes while the index is made).

## Result

Share found and errors (300,000 rows; ten queries):

| Permission group (rows visible) | Largest distance error | Chunks found, mean / lowest | Documents found, mean / lowest | Rows outside the permission | Short return equals the rows visible |
|---|---|---|---|---|---|
| every row (300,000) | 7.8e-8 | 0.974 / 0.964 | 1.0 / 1.0 | 0 | - (1,801 returned) |
| 1% (3,041) | 6.0e-8 | 0.985 / 0.977 | 1.0 / 1.0 | 0 | - (1,801 returned) |
| a few (53) | 7.4e-8 | 1.0 / 1.0 | 1.0 / 1.0 | 0 | yes (53) |
| 5 centres (1,494) | 6.6e-8 | 0.990 / 0.984 | 1.0 / 1.0 | 0 | yes (1,494) |

- After adding 20,000 rows with ten maintenance runs and a compaction,
  and after making the index again, the lowest share of chunks found was
  0.957 and 0.960.
- Documents were all found: the chunks of a document sit near one centre
  in this data, which real text need not do.

Speed (one core, every row visible, median of ten queries, milliseconds):

| Rows | Every chunk, 304 | Every chunk, 1,801 | Index, 304 | Index, 1,801 | Making the index | Index size |
|---|---|---|---|---|---|---|
| 10,000 | 7.6 | 9.8 | 4.9 | 13.4 | 0.0 s | 3.9 MB |
| 30,000 | 38.5 | 39.6 | 5.9 | 18.0 | 0.2 s | 11.6 MB |
| 100,000 | 116.1 | 125.5 | 9.2 | 22.7 | 0.7 s | 38.8 MB |
| 300,000 | 335.4 | 373.1 | 14.7 | 30.1 | 2.0 s | 116.5 MB |

- At 10,000 rows the index is slower than comparing every chunk for the
  depth the package asks (1,801); from 30,000 rows it is faster. The
  package makes no index below 30,000 chunks.
- The index takes about 390 bytes per row.

Behaviour:

| Checked | Result |
|---|---|
| The same request five times (1,801 rows) | the same rows each time |
| 401 rows of one vector among 5,000, depth 50 | the same 50 rows in ten runs; pages of 7 had no overlap and no gap. Which tied rows come first is lance's choice, not the uid order |
| A cosine search over an index of L2 distance | lance warns and compares every chunk: the same rows and order as with the index bypassed |
| Rows added after the index | found before maintenance; counted as unindexed |
| Maintenance (index step) | adds a segment, keeps the index's id; merging segments reduced them |
| Compaction (`compact_files`) | changes the index's id |
| A handle opened before the index | answers without it; after `checkout_latest()` it uses the index |
| Listing the indexes (300,000 rows) | median 0.14 ms with the vector index, against 34 ms for one search with the index |
| Writes from another connection while the index is made (200,000 rows; an add of 1,000, a delete and an update, started 0 to 1.4 s into the making, ten runs) | 10 of 10 overlapped the making; in all ten the three writes were kept and the making raised nothing. The index held the rows of the version it started from; the rows written meanwhile were unindexed |

## Memory of making the index

The probe's `memory` part makes a 300,000-row table, then makes the index
in a separate process that only opens the table and makes it, so the
memory is that of making the index:

| Measure | Value |
|---|---|
| Rows, dimensions | 300,000 chunks of 384 dimensions (documents of 1 to 20 chunks) |
| Memory of the process after opening the table | 168 MiB |
| Its peak while making the index | 1,027 MiB (859 MiB more) |
| Time to make the index | 2.2 s |

Run on 2026-11-23 with the probe (one core, limited to 3 GiB); the raw
result is `raw/j-vector-index-memory-lancedb-0.41.0+pylance-14.0.2.json`.
The peak is the process's largest resident memory (`ru_maxrss`). The
memory grows with the rows and the dimensions; measure it on your own
data before relying on it.

## Not checked

- Vectors of the real model and real text: the share found may be lower
  when the chunks of a document spread out.
- More than one core, network file systems, writes from another process
  while the index is made.
