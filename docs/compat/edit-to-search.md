# From an edit to the search

How long after a change a document is found again with its new text: one
edit, a document behind other work, a folder of 500 documents renamed, a
rebuild of the catalog, and a workflow transition; for keyword search, and
for vector search with the real model. The times of "After editing the
text" in [search-behaviour.md](../search-behaviour.md) come from here.

## What was measured

- A Plone site of the test layer, on a real LanceDB directory, with
  synthetic content. The probe ran the worker's rounds itself, one after
  the other: the times do not include the worker's poll interval, nor the
  time other processes take to see a new table version.
- Keyword search: from the commit of the change until a keyword search
  with the new text finds the document.
  - (a) one edit, ten times; the commit time with and without the body
    version;
  - (b) one edit behind 200 queued jobs, three times;
  - (c) a folder of 500 documents renamed, three times: until every
    document is found again, and for each document;
  - (d) the catalog rebuilt (500 documents), once;
  - (e) a workflow transition, ten times: the body version must not
    change, and the document must stay found.
- Vector search, with the real model (`intfloat/multilingual-e5-small`,
  on the CPU, 8 threads): a document counts as found when all its chunks
  carry its current body version. 500 documents in a folder, each with
  a synthetic body of about 416 characters: a condition of the input,
  chosen before the run, which the raw output below does not record. The
  first embedding of them was timed too. (a) one edit of the text, ten
  times; (c) the folder renamed, once.

## Environment

- lancedb 0.41.0, pylance 14.0.2, Plone 6.2, Python 3.13, x86_64, a local
  disk; limited to 4 GiB of memory. Synthetic data only.
- Run on 2026-11-20 with the package's code of that day. The probe script
  is not part of this repository.
- Raw output (seconds): `raw/edit-to-search-keyword-lancedb-0.41.0+pylance-14.0.2.json`
  and `raw/edit-to-search-vector-lancedb-0.41.0+pylance-14.0.2.json`.

## Result

Keyword search:

| Case | Result |
|---|---|
| (a) one edit | median 0.028 s, largest 0.032 s |
| (a) commit time | median 3.5 ms with the body version (largest 4.3 ms), 3.1 ms without |
| (b) behind 200 jobs | median 0.30 s, largest 0.32 s |
| (c) folder of 500 renamed | every document found again after 3.80, 3.98 and 4.17 s; none missing |
| (d) catalog rebuilt | 6.69 s |
| (e) workflow transition | the body version unchanged, 10 of 10; found before any round of the worker, 10 of 10 |

Vector search:

| Case | Result |
|---|---|
| First embedding of the 500 documents | 11.8 s |
| (a) one edit of the text | median 0.072 s, largest 0.075 s |
| (c) folder of 500 renamed | 500 body versions changed; every document found again after 13.3 s (each document: median 8.6 s); none missing |
| Largest resident memory | 1.6 GiB |

## Not checked

- The poll interval of a worker that runs on its own, and readers in other
  processes.
- The vector search through the search API (the chunks' body versions
  stand for it).
- Larger folders, real text, other machines.
