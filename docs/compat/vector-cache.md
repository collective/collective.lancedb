# The vector cache table

How a table of the vector cache's shape behaves on LanceDB: writing,
looking up keys, the size of a row, and the schema metadata the cache
keeps its fingerprint in. The probe is `probes/h_vector_cache.py`.

## What was measured

- A table of the cache's shape: a key (the hex SHA-256 of a chunk's text)
  and a vector of 384 dimensions, a BTREE index on the key, and the schema
  metadata of the cache.
- 100,000 rows of synthetic vectors, written with `merge_insert` in
  batches of 10,000, as an import writes them.
- The time to write, to index the key, and to write the same 10,000 keys
  again; lookups of 64, 320 and 512 keys with `IN` (most of them there),
  with every row indexed, with 10,000 rows not indexed yet, and after an
  optimization; whether the plan uses the index of the key.
- Keys repeated within one batch; the bytes per row before and after old
  versions are removed, for a hex key and a 32-byte binary key; the
  schema metadata after an optimization, the removal of old versions and
  opening the table again.

## Environment

- lancedb 0.41.0, pylance 14.0.2, x86_64, a local disk. Limited to 2 GiB of
  memory. Synthetic data only.
- The numbers below were taken on 2026-11-22 with the scripts the probe
  was written from. The probe itself was run again on a small table only,
  to check that it runs to the end; those numbers are not given here.
- Where the numbers come from: the bytes per row after removing old
  versions were computed from the two tables that run left
  (`raw/h-vector-cache-sizes.json`). For the times, the bytes per row
  right after an optimization and the other behaviour, only the result
  table below, as it was written down at the time, remains; their raw
  output was not kept.

## Result

| Measure | Value |
|---|---|
| Writing 100,000 rows (10 batches) | 1.09 s |
| Indexing the key (BTREE) | 0.04 s |
| Writing the same 10,000 keys again | 0.15 s; still 100,000 rows |
| 64 keys (48 there, 16 not) | median 3.8 ms, max 4.5 ms; all 48 found |
| 320 keys (256 there, 64 not) | median 6.6 ms, max 7.4 ms; all 256 found |
| 512 keys (448 there, 64 not) | median 7.7 ms, max 24.9 ms; all 448 found |
| 64 keys with 10,000 rows not indexed | median 16.8 ms, max 22.7 ms |
| 64 keys after an optimization | median 4.2 ms; every row indexed |
| The plan | uses the index of the key (`ScalarIndexQuery`) |

Bytes per row (the key and the vector take 1,600 bytes as a hex string,
1,568 as 32 bytes):

| Key | After removing old versions | Right after an optimization |
|---|---|---|
| hex string (64 bytes) | 1,616.1 | 3,232.7 |
| binary (32 bytes) | 1,604.8 | 3,209.7 |

- Right after an optimization, the files of the old version stay until
  old versions are removed, so the directory is about twice its size.
- The hex key costs 11 bytes per row more than the binary key (0.7%).
- Keys repeated within one batch are not merged by `merge_insert`: a
  batch of the same new key three times wrote three rows. Removing the
  repeats from the batch first writes one row per key, and a later batch
  with that key adds nothing.
- The schema metadata survived the writes, an optimization, the removal
  of old versions and opening the table again.

## Not checked

- Tables larger than 110,000 rows.
- Lookups from several processes at once.
