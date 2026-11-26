# Operations

## The status page

`@@lancedb-status` at the site root, for users with the permission
`collective.lancedb: Manage search` (Manager and Site Administrator). It is
also linked from the settings, Site Setup, **LanceDB search**. Opening the
page only reads.

It lists, for the process that served the page:

| Item | What it shows |
|---|---|
| `worker` | This process's role and, in a writer, its worker: whether it runs and holds the lease, why it does not write (`blocked_reason`), the check of the LanceDB directory (`store`, with the file system type under `filesystem`), the lancedb and pylance versions (`compat`), counters of conflicts, slow writes and skipped jobs, the last duplicate scan. `conflicts` counts the ticks whose commit met an edit (in the queue), and also the commits that publish a version after maintenance and those of the duplicate scan; `sweep_conflicts`, `reconcile_conflicts` (the [periodic reconciliation](#periodic-reconciliation), which reads the same range again next time) and `after_commit_conflicts` count those of their own steps. `writer_id` holds the host name. |
| `lease` | Who holds the lease, and until when. |
| `outbox` | Jobs waiting (`pending`), jobs that failed for good (`dead`), the oldest waiting job, and the progress of a build (`build`). The counts include unpublished content. `required_body_contract` is the site's extraction contract (see [After upgrading the add-on](#after-upgrading-the-add-on)). `reconcile` is the periodic reconciliation: where the pass under way stands, and the figures of the last pass (`documents` looked at, `queued` for writing again, `cut_ranges` written again whole, and `rows_beyond_catalog` and `versions_beyond_catalog`: the net difference between the live rows, or the versions, and the catalog's documents. Orphaned rows add to it and missing rows take from it, so they can cancel out: 0 does not prove that nothing is out of place). |
| `index_type`, `build_state` | The type of `SearchableText`, and the build marker (`not_built`, `building`, `ready`, `failed`). |
| `freshness`, `published` | The table version this process reads, and the one the writer published. |
| `tables`, `rows`, `unindexed_rows` | The table names in use and not in use (see [The site's tables](#the-sites-tables)), rows (including deleted documents kept as markers), rows not yet in the full-text indexes. |
| `index_segments` | For each index of the documents table in use, its number of segments. An optimization usually adds a segment for the rows it indexes, and merges an index that has more than 8; LanceDB can also change the count while it writes. The segments of the vector index of the chunks table are in `vector.index` ([vector.md](vector.md)). |
| `manifest` | The versions of the code that built the table, and which ones differ from the running code. |
| `writes_held`, `rebuild`, `rebuild_last`, `requests` | Why writing is paused, the state of a rebuild, how the last rebuild ended, maintenance actions asked for and their results. |
| `settings` | The registry settings and the lowest retention readers need. |
| `reason_counts` | How many times this process reported each reason (see [reasons.md](reasons.md)). |
| `vector` | Vector search: the setting, whether this process can embed and why not (`embed_blocker`), the state of the vectors, documents waiting or set aside (counts only), rows of the chunks table of vector search, and the model loaded in this process. See [vector.md](vector.md). |

An item that cannot be read is listed under **Could not be read**; the rest
of the page is still shown. The page never shows uids, document text or
user names.

### What to watch

The items to look at first, and what to do. `reason_counts`,
`vector.site_search_fallbacks` and the counts of `vector.cache` (all
since the process started) are running totals: a count above zero is not a fault by itself; read how it
grows together with the present state. The other items show the present
state.

Each line starts with what it asks of you: **Wait** (it goes on by
itself), **Fix** (a setting or the environment, then it goes on),
**Retry** (press the retry once the cause is fixed) or **Rebuild** (press
the action that makes the table again).

| Look at | When | Then |
|---|---|---|
| `warnings` | Any warning | See [Warnings](#warnings); each says what to do. `writer_blocked` and `request_not_taken` mean writing does not go on; `outbox_dead` means the jobs of some documents stopped. |
| `outbox.pending` | It keeps growing while `request_not_taken` or `writer_blocked` is shown | **Fix**: no writer takes the work; see those warnings. New saves alone keep it above zero. |
| `outbox.dead` | Above zero | **Retry**: press **Retry failed jobs** once the cause is fixed (see failed jobs under [Maintenance actions](#maintenance-actions)). Until then, a document whose row holds an older text than the document is out of the search. |
| A document is missing from search results | Found by nothing, or not by its current text | It is out of the search until its text is written again: see [How a document comes back](search-behaviour.md#how-a-document-comes-back) for what writes it again and what to press. |
| `unindexed_rows`, `index_segments` | They stay high after optimizations | **Retry**: press **Optimize the table**; see `segments_high` and `fragments_high`. |
| `reason_counts` | A reason grows | See [reasons.md](reasons.md) for what it means. |
| `vector.embed_blocker`, `vector.engine_state` | `embed_blocker` not empty while vector search is on, or `engine_state` `failed` | **Fix**: this process does not embed (the extra, the thread count, the model directory; `engine_failure` says why). The documents wait and go on once it is fixed. |
| `vector.state`, `vector.pending` | `building` | **Wait**: every document is being embedded (the first build, or **Build the vectors again**). It is done when `state` is `ready` **and** `pending` is 0; `pending` can be 0 while it still builds, since it counts saved documents only. Documents can be left over even then: when `failed` is above zero, fix the cause (`vector.last_error`) and press **Retry failed embeddings**; every document went in only when `failed` is 0 too. |
| `vector.contract_check` | `model_mismatch` | **Rebuild**: the vectors are of another model; press **Build the vectors again**. |
| `vector.search_reason` | Not empty while vector search is on | Vector and hybrid searches do not answer in this process; the reason says why ([vector.md](vector.md)). |
| `vector.site_search_fallbacks` | A reason grows | The search page answers by keywords for that reason ([vector.md](vector.md)). Right after a reader starts, `embedding_unavailable` grows while it loads the model: **Wait**. |
| `vector.pending`, `vector.failed` | `failed` above zero, or `pending` not going down while no document is saved | **Retry**: documents are set aside or wait; see `vector.last_error`, fix the cause, then press **Retry failed embeddings**. |
| `vector.cache.state` | `null`, `absent`, `checking` or `refused` | `null`: **Wait** until the writer has loaded the model. `absent`: normal on a site without a cache, nothing to do; if a cache was imported, **Fix**: check that the table is there (`tables.vector_caches`), that its fingerprint hash is the model's, and that the writer was started again after the import. `checking`: **Wait**, the sample is checked while embedding. Every text the cache holds is still embedded by the model meanwhile and counted in `vector.cache.checked`, not only the 16 of the sample: the state moves to `active` at the end of the round in which the sample passed, so `checked` is usually more than 16, about the chunks of the first round's documents. Only chunks whose text the cache holds count toward the sample of 16 (at most two per document); a chunk whose text is not in the cache does not count. The cache is looked up by the text of each chunk, so chunks with the same text as another document's are found and count; after an edit, the chunks whose text did not change take the document's own vectors and do not count. On a running site where few documents are written again, the state may stay `checking` until the next whole reindex or rebuild: that is not a failure, and nothing is lost, since the texts are embedded by the model as they would be without a cache. A writer started again begins `checking` afresh ([vector.md](vector.md#the-vector-cache)). `refused`: **Fix**, see `vector.cache.reason` ([vector.md](vector.md#the-vector-cache)). Until it is fixed the cache answers nothing: a reindex meanwhile embeds every text through the model, so fix it before a large reindex. |
| `vector.index_due` | `true` (warning `vector_index_due`) | **Rebuild**: press **Build the vector index** when few documents are being saved ([vector.md](vector.md#the-approximate-index-of-the-vectors)). While it is made, `vector.index_building_since` says since when: **Wait**. |
| `vector.truncated_docs` | Above zero | That many documents are cut at 256 chunks now: the rest of their text is not embedded. List them with `truncated_documents` ([vector.md](vector.md#documents-cut-at-the-chunk-limit)) and shorten or split them if they must be found by their later text. It can be behind until the next pass over every document after a lost transaction ([vector.md](vector.md#documents-cut-at-the-chunk-limit)). `null` on a site whose vectors were built before this count was kept: it is counted from the next **Build the vectors again**. |

## Warnings

| Warning | Meaning |
|---|---|
| `manifest_missing` | The site has no record of the code that built its table (installed before the record existed, or never built). It is recorded at the end of the next build. |
| `manifest_broken` | The record of the table cannot be read; searches answer `lance_unavailable`, and the actions that need the record are refused. It is not repaired by itself (nor by applying the profile again): an administrator has to look into it. |
| `rebuild_needed` | The table was built with other index settings, normalization or text extraction than the running code. Searches go on; **Rebuild the index into a new table** or, for the text extraction alone, **Index every document again** brings it up to date. |
| `schema_mismatch` | The table's columns differ from the running code's. Searches return no results, with the reason `manifest_mismatch`, and writing is paused. `manifest.kind` says which columns: `columns` (the normalized copies of the text) is fixed by **Rebuild the index into a new table**; `schema` (the document columns) by **Build the index again from empty**. A table of the version before the date columns shows `columns` while the writer adds them: searches go on meanwhile (see [The date columns](#the-date-columns)). |
| `writes_held` | Writing to the table is paused (`writes_held` says why); saved documents wait in the queue. |
| `rebuild_failed` | A rebuild stopped (`rebuild.failed_reason` says why) and no longer pauses writing. **Discard the rebuild**, then start again. See [When a rebuild fails](#when-a-rebuild-fails). |
| `orphan_tables` | Numbered tables of this site exist although the site has no record of them. |
| `unverified_pair` | The installed lancedb and pylance versions are not a pair that was checked together, though each is in the supported range. The process also logs it once at start-up (a warning). |
| `pair_out_of_range` | A version is outside the supported range; this process does not write. The process also logs it once at start-up (an error). |
| `pair_differs_from_writer` | This process has another lancedb and pylance pair than the writer recorded when it bound the directory (`pair` shows both): hosts with different versions open the same tables. Searches go on. The first search of the process also logs it once. Install the same versions on every host. |
| `writer_blocked` | The worker of this process does not write (`worker.blocked_reason`, or this site in `worker.site_blocked`). For `reset_target_is_previous`, press **Build the index again from empty** once more (see [Building the index again from empty](#building-the-index-again-from-empty)). |
| `keepalive_exceeded` | A long step (maintenance, a duplicate scan, an action run after the tick) held the lease longer than allowed (30 minutes): this process stopped extending the lease and may no longer hold it. The tick stops there and writes nothing more; the next tick takes the lease again, checks every site as after a start, runs the maintenance again and publishes its version, and reads a duplicate scan again. A count that keeps growing means a table whose maintenance or scan takes longer than 30 minutes every time: its version is then not published after maintenance, or its scan does not end. |
| `retention_below_reader_bound` | `collective.lancedb.retention_seconds` is below what readers need. |
| `segments_high` | An index of the documents table has more than 50 segments (`index_segments`): optimizations do not run, or do not finish. Look at the last result next to **Optimize the table**, and press it. |
| `fragments_high` | A table (the documents table, or the chunks table of vector search) has more fragments (`tables.fragments`) than its optimization usually leaves plus two rounds of the writes that start one. A guide, not a proof: an optimization may have been missed or may not finish. Look at the last result next to **Optimize the table**, and press it. |
| `reader_stale` | This process reads an older version of the table than the writer published, for longer than the grace. Waiting a little longer (`catching_up`) is not a warning. |
| `duplicates_found` | The last duplicate scan found uids with more than one row. |
| `outbox_dead` | Some jobs failed for good; **Retry failed jobs** queues them again. |
| `request_not_taken` | A maintenance action asked for a minute ago or more has not been taken by a worker: no writer is running. |
| `composite_index_hides_acl` | A composite catalog index includes `allowedRolesAndUsers` and takes that key out of the query before the full-text index sees it. Results are still checked by the catalog, so nothing is shown that should not be, but LanceDB returns more candidates. Remove `allowedRolesAndUsers` from the composite index. |
| `index_not_replaced` | The add-on is installed but `SearchableText` is not its index. |
| `role_none` | This process has the role `none`. |
| `contract_behind` | The site requires a newer extraction contract than the code of this process: an upgrade step raised it. Workers of this code leave the site alone, and searches by this code show no row extracted by the older contract. Run the current code in every process. The warning shows only in processes of the older code: when work piles up and the page shows no warning, check which process holds the writer's lease and which code it runs. |
| `vector_not_installed` | Vector search is turned on, but this process lacks the extra `[vector]` (see [vector.md](vector.md)). |
| `embedding_threads_not_set` | Vector search is turned on, but `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` is not set in this process: it neither embeds nor answers vector searches. |
| `model_mismatch` | The vectors in the table were made with another model than the one configured; vector searches answer `model_mismatch` until the vectors are built again. |
| `embedding_unavailable` | Vector search is turned on, but this process could not load the model (`vector.engine_failure` says why). |
| `model_cache_not_set` | Vector search is turned on, but `FASTEMBED_CACHE_PATH` is not set: the model would land in a temporary directory. |
| `vectorize_failed` | Some documents could not be embedded and were set aside (`vector.failed`). |
| `vector_missed` | A pass over every document is to start: the vectors are compared with the documents again (after the documents table went back to older rows, or a write to the vectors failed; see [vector.md](vector.md#when-keeping-the-vectors-in-line-fails)). |
| `vector_backlog_stalled` | Documents wait to be embedded (`vector.pending`), but this process cannot embed: vector search is off, or the extra or the thread count is missing. |
| `vector_index_due` | The table has enough chunks and no approximate index (`vector.index_due`): press **Build the vector index** when few documents are being saved ([vector.md](vector.md#the-approximate-index-of-the-vectors)). Not shown while it is being made. |

## After upgrading the add-on

Open the status page and look at the warnings `rebuild_needed`,
`schema_mismatch` and `writes_held`, and at `manifest.kind`:

| `manifest.kind` | Searches | Writing | What to do |
|---|---|---|---|
| `none` | go on | goes on | Nothing. |
| `index` (`rebuild_needed`) | go on | goes on | **Rebuild the index into a new table**. When only the text extraction differs (`manifest.stale` has `extractor` as its only key, with the recorded and the current version), **Index every document again** is enough. |
| `columns` (`schema_mismatch`) | no results (`manifest_mismatch`) | paused | **Rebuild the index into a new table**. A table of the version before the date columns is the exception: searches go on and the writer adds the columns itself ([The date columns](#the-date-columns)). |
| `schema` (`schema_mismatch`) | no results (`manifest_mismatch`) | paused | **Build the index again from empty**. |

`CHANGES.md` says which versions need the table to be built again.

### The date columns

This version keeps `created` and `modified` in both tables, for ranges in
vector and hybrid search. The writer adds them in place to tables of the
version before; nothing is built again.

- **The documents table**: until the writer has added the columns, the
  status page shows `writes_held` `columns` and `manifest.stale` lists
  `columns`. Searches go on meanwhile (the table of the version before is
  read as it is), and edits wait in the outbox. The writer adds the
  columns in its first round, records them, and writes again from the
  next round; the log says `the documents table ... was given the date
  columns`. Any other difference of columns is refused as before. Upgrade
  the reading processes before the writer, or all of them at once: a
  reader of the version before finds no results (`manifest_mismatch`)
  once the writer has recorded the columns.
- **The chunks table** gets them with the key column (below), in the
  first round with vector search on; the line that says so comes once the
  model is loaded (step 2 below). A site without vector search keeps its
  chunks table as it is.
- **The rows** get their dates when they are written. The extraction
  version goes up (`rebuild_needed`): run **Index every document again**,
  once the documents table has the columns (and, with vector search on,
  the chunks table too), to write every row with its dates (and, with
  vector search on, every chunk with its dates, and with its key when the
  revision of the model is known; see
  [vector.md](vector.md#an-edit-that-leaves-the-text-as-it-was)). The
  exceptions are in the checks below. The
  warning goes when that run ends; it does not say that the columns are
  there.

Before **Index every document again**, check, for the site, on the writer
(a warning that is not there is not enough: the writer may not have tried
yet).

On a site without vector search (turned off, or without the extra
`[vector]`), the documents table alone is checked: no line about the
chunks table comes.

1. The status page shows `writes_held` empty and `manifest.stale` without
   `columns`.

With vector search on, check the chunks table too:

2. The writer's log, since it was last started, has `site <site>: the
   chunks table has the key and date columns; keys are made for model
   revision <revision>`. It comes once per process and site, once the
   writer has seen the new shape on the table itself (after adding the
   columns, or on a table that had them), before it embeds anything; so
   only with vector search on and the model loaded. When it ends with `no
   keys are made: the revision of the model is not known` instead (and
   `vector.model_revision` on the status page is `null`), the rows get
   their dates but no keys: the vectors of unchanged chunks are not used
   again.
3. Neither `could not be added` warning is in that log.

Read these for that site, in the log of that writer since it was last
started, and in the state of that writer process. When the line of step 2
does not come, or the vectors do not advance, look at the writer's
warnings: the status page does not show why. A chunks table of a shape
this version does not know is not written to: nothing is embedded and the
work waits, with the warning `the chunks table has a shape this version
does not write; nothing is embedded until it is rebuilt` in each round
that reaches it, while the status page can show `vector.state` `ready`
and no error. **Build the vectors again** makes the table anew.

When a column could not be added, fix the cause, start the writer again
and check again. If **Index every document again** ran while the chunks
table lacked the columns, its chunks were written without dates and keys,
and adding the columns later does not write them again: run it once more.

### The key column of the chunks table

The chunks table gets a column for the key of each chunk's text and
model with the date columns, in place, in the writer's first round with
vector search on after the upgrade: nothing is built again, and searches and writes go on.
The rows made before have no key; each document is embedded once more as
before, and from then on an edit uses the vectors of its unchanged chunks
([vector.md](vector.md#an-edit-that-leaves-the-text-as-it-was)). When
the columns cannot be added, the log says `the key column could not be
added to the chunks table` once, and the writer embeds as before, without
keys and dates; it tries again when it is started again (or after
**Build the vectors again**, whose new table has the columns). A table of
a shape this version does not know is not written to (above).

When the writer can write keys (step 2 above names the revision of the
model), the run of **Index every document again** after the checks above
gives every chunk its key as well as its dates: every document is
embedded once and its keys are written; later edits use the vectors of
their unchanged chunks. A cache made from a copy of the site just before the upgrade and
imported spares the model (see
[vector.md](vector.md#before-a-step-that-embeds-every-document-again)):
once it is `active` it answers for the texts it holds; while it is
`checking`, and for texts it does not hold, the model embeds.

### Going back to an earlier version

Going back is not the upgrade undone. Once the writer has given the
documents table the date columns and recorded them, an earlier version
finds other columns than its own: its searches return no results
(`manifest_mismatch`) and its writer pauses (`writes_held` `columns`). It
is not made to work by putting its code back alone, and the record of the
columns must not be set back by hand. To run an earlier version, either
restore a backup of the tables and of the site made with it (see
[Backups](#backups)), or build the tables again with that version, as its
own documentation says for other columns, and build the vectors again:
search is stopped or partial until that is done. Upgrading the readers
before the writer (above) is a step of the upgrade; it is not a way back.

### Dates of the rows read as the catalog reads them

From this version the worker reads the publication dates of a document
(`effective`, `expires`) as the catalog's date indexes read them. Before,
on a server whose time zone is not UTC, a date given without a time zone
(a `DateTime` made from a Python `datetime`, a date written with slashes,
or a Python `datetime`) could be written off by the server's offset.

The version of the text extraction was raised for this (and again for
the date columns), so after the upgrade every site whose table was up to
date before shows `rebuild_needed`, with `extractor` in `manifest.stale`
(for example `{"extractor": ["extract-1", "extract-3"]}`, the recorded and
the current version; it is the only key once the writer has added the
date columns, and while it has not, `columns` is there too). This
is expected, on a UTC server too: whether rows were written on a server
in another time zone before is often not known. To bring the rows up to
date:

1. Upgrade the code in every process. With vector search on, make a
   cache from a copy of the site just before the upgrade and import it, to
   spare the model (see
   [vector.md](vector.md#before-a-step-that-embeds-every-document-again)).
2. With a cache imported, check first that `vector.cache.state` is
   `checking` or `active`: while it is `refused` or `absent`, every text
   is embedded through the model. `checking` is enough: on a site where
   few documents are written, it becomes `active` during this step. Then
   press **Index every document again** and let it finish. Searches go on
   meanwhile with the rows and vectors there are; their dates stay as
   they were until a document is written again.
3. Make sure that every document was written again, the ones the build
   had to try again included. `build_state` stays `ready` during
   **Index every document again**, so it does not tell the end: wait until
   `outbox.build` is `null` (no build under way). The build ends before
   the documents it had to try again are written: they wait as ordinary
   jobs. So, after that and with few documents being edited, wait until
   `outbox.pending` is 0 and `outbox.dead` is 0. When `outbox.dead` is
   above zero, fix the cause, press **Retry failed jobs** and wait again
   for both counts to be 0.
   `outbox.pending` counts deletions too: it is 0 once their rows of the
   documents table are written. Their vectors are removed in the same
   step; when that removal fails, the job is still completed,
   `vector.after_apply_failures` grows, the log has a warning, and the
   vectors go later, with the comparison of every document (see
   [When keeping the vectors in line fails](vector.md#when-keeping-the-vectors-in-line-fails)).
   So, to know that the vectors of the deleted documents are gone too,
   also check that `vector.after_apply_failures` did not grow.
   `vector.pending` is not the count to wait for after a deletion: a
   deleted document leaves it, and is in it only when the step that
   follows a keyword write failed, until the worker removed its vectors.
   A script that reads these counts from the ZODB begins a new
   transaction before each read (`transaction.begin()`): otherwise it
   keeps reading the values of the transaction it began with.
4. Only then look at the vectors. With vector search on, wait until
   `vector.state` is `ready` with `vector.pending` and `vector.failed` at
   0. Every document is embedded again (without a
   [vector cache](vector.md#the-vector-cache), all of them through the
   model). Check that a reader finds a known document of a range in vector
   and hybrid search.
5. Only then rely on ranges of dates in vector and hybrid search.
   Until the rows are written again, a row whose date is off can be left
   out by the range in LanceDB; keyword search and the catalog's own
   answers are right meanwhile. A site whose rows were all written on a
   UTC server is not affected; the order above is still the safe one when
   that is not known.

Steps 2 to 4 overlap: the vectors are embedded while the build runs, so
`vector.pending` grows during step 2. Read the three as one stretch: look
at the cache's state and at how its counts grow over the whole stretch,
not over step 4 alone. `vector.cache.missed` counts the texts a lookup did
not find in the cache; it is not the whole work of the model, nor its
time (while the cache is `checking`, texts it holds are embedded by the
model too, and documents are also embedded whole for other reasons).

The warning goes away when the build ends, before the retries of step 3
are written: **the warning gone does not mean that the rows are up to
date.** Steps 3 and 4 tell that.

Some upgrades change what the extracted text may hold (a field no longer
indexed, a stricter masking): the text extracted by the older code must
not be used any more. Such an upgrade raises the extraction contract, in
an upgrade step. Deploy it in this order:

1. Install the new code in **every** process (writers and readers).
2. Run the upgrade step and commit it. From then on, searches use no row
   extracted under the older contract, and the worker writes the
   documents again; until it has, they are out of the search.
3. Let users back in.

The site's contract is never lowered. After step 2, a process still
running the older code writes nothing for the site, uses only rows of the
newer contract, and shows the warning `contract_behind`. Going back to
the older code before step 2 brings the older rows back into the search.

## Maintenance actions

The actions are buttons on the status page. Those marked as confirmed need
the **Confirm** box ticked. They change the site's records only; anything
written to LanceDB is written by the indexing worker afterwards. Actions
that the worker runs are only asked for: it takes them on its next round.

| Action | What it does | Confirm |
|---|---|---|
| **Optimize the table** | Asks the worker to optimize the site's tables now: the documents table and, with vector search, its chunks table. | no |
| **Look for duplicated rows** | Asks the worker to scan the table for duplicated uids. | no |
| **Delete tables no longer used** | Asks the worker to delete this site's numbered tables that are neither the current one, the previous one kept for going back, nor one being built. | yes |
| **Index every document again** | Queues every document; the table and the build marker stay. Does nothing while a build runs. With vector search on, the end of the build also has the vectors compared with the documents again (see [vector.md](vector.md#when-the-documents-table-changes)). | yes |
| **Build the index again from empty** | Starts a new, empty table under a new number and builds it. Searches answer `not_built` until it is done. The old tables stay until **Delete tables no longer used**. Use it when the columns changed or the table is damaged. | yes |
| **Mark the index ready** | Declares the index ready by hand (refused while a table is built from empty). | yes |
| **Retry failed jobs** | Queues the failed jobs again, up to 1,000 at a time. | no |
| **Stop keeping the previous table** | Forgets the table kept for going back after a rebuild. | yes |
| **Rebuild the index into a new table** | Copies the current table into a new one and switches to it (see below). Saved documents wait until the switch. | yes |
| **Discard the rebuild** | Forgets a rebuild, running or failed. Its table is left for **Delete tables no longer used**. | no |
| **Go back to the previous table** | Makes the table kept after the last switch the current one again. | yes |
| **Bind a new store** | Gives the LanceDB directory a new, empty store when it no longer matches the site's record: every site's index is built again (see [zeo.md](zeo.md)). In the writer process only. | yes |
| **Adopt the directory** | Records the directory as the store, keeping its tables, when they are the right ones (see [zeo.md](zeo.md)). In the writer process only. | yes |
| **Retry failed embeddings** | Makes the documents that could not be embedded wait to be embedded again (see [vector.md](vector.md)). | no |
| **Build the vectors again** | Asks the worker to empty the chunks table of vector search and embed every document again with the configured model (see [vector.md](vector.md)). Vector and hybrid searches answer `chunks_not_built` until it is done. The line next to it says when it is over: `vector.state` is `ready` and `vector.pending` is 0, with `vector.failed` at 0 too. Its results (received, then the table emptied) are not the end of the work. | yes |
| **Build the vector index** | Asks the worker to make the approximate index of the vectors of the chunks table, or to make it again (see [vector.md](vector.md)). Nothing is made below 30,000 chunks (`below_threshold`), nor while the vectors are built again (`skipped_rebuilding`). The worker writes nothing else while it runs: press it when few documents are edited. | yes |

Next to each button, the page shows a request the worker has not taken
yet, or the last result, in words; see
[The status page during these actions](#the-status-page-during-these-actions).
Starting a rebuild and going back to the previous table say next to
their confirmation what they cost.

An action that needs the site's records of its tables is refused when
they are missing ("apply the profile of collective.lancedb again": the
profile makes the missing records) or cannot be read (the warning
`manifest_broken`).

Failed jobs (`outbox.dead`) matter while they wait. While the text of a
document has failed, its row holds an older text than the document: no
search uses it, so the document is out of the search. **Retry failed
jobs** queues each document's text again (a job that keeps failing comes
back as failed). The periodic reconciliation leaves documents with a
failed job alone, so that a text that cannot be extracted is not tried
again and again.

The worker optimizes the table by itself after
`collective.lancedb.optimize_rows` written rows, after 150 writes, or when
rows have waited outside the full-text indexes for an hour (the default),
also on a site with no other work. Writing documents adds small pieces
to the table (fragments) until the next optimization joins them; writing
the same document again does not add one. Written one document at a time,
the rows stay far from `optimize_rows` while the fragments pile up, which
is why the number of writes counts too, and why every optimization the
worker runs joins the fragments, however few. The
chunks table of vector search is counted the same way, its permission
changes and deletions included. The status page shows each table's
`fragments`. An optimization joins the small fragments only: fragments
of 100,000 rows or more stay, so a large table keeps about one per
100,000 rows after a working optimization, and gains one per write until
the next. The warning `fragments_high` comes when a table holds more than
that plus two rounds of 150 writes. It is a guide, not a proof: an
optimization may have been missed or may not finish (see its last result
on the page), but a table with uneven fragments can also cross it while
the optimizations work.

## The site's tables

Each site has one documents table that answers searches, the **current**
table. The status page lists the tables under `tables`:

| Key | What it is |
|---|---|
| `active` | The current table: searches read it and the worker writes to it. |
| `previous` | The table that was current before the last switch, kept for **Go back to the previous table**. Empty when there is none. |
| `build` | The table a rebuild is copying into. Empty when no rebuild is recorded. |
| `unused` | This site's other tables on disk. Nothing reads or writes them; **Delete tables no longer used** removes them. |
| `vector_caches` | The [vector cache](vector.md#the-vector-cache) tables of the directory, shared by its sites. **Delete tables no longer used** leaves them; they are removed with `drop`. |
| `rollback_until` | The time of the last switch or rollback plus seven days. Shown for information only: nothing happens when it passes, and going back is still possible afterwards. |

Tables are numbered. The first table has the name
`documents__<site key>`; the later ones `documents__<site key>__t<number>`.
Each rebuild and each build from empty takes a number that was never used
by the site before, so a new table never takes the name of the previous
table or of a table left on disk. Which number is current is recorded in
the ZODB only; the table names carry no state.

Tables are never deleted by themselves.

## When writing is paused

`writes_held` on the status page says that the worker does not write to the
site's table, and why:

| `writes_held.reason` | Why | Ends when |
|---|---|---|
| `rebuild` | A rebuild is running. `writes_held.seconds` counts from its start. | The rebuild switches to the new table, fails, or is discarded. |
| `columns` | The table's normalized text columns differ from the running code (`manifest.kind` is `columns`). | A rebuild switches to a new table. |
| `schema` | The table's document columns differ from the running code (`manifest.kind` is `schema`). | A build from empty is done. |

For `columns` and `schema`, `writes_held.seconds` is empty: the start is
not recorded. The age of the oldest job in `outbox` shows how long
documents have been waiting.

While writing is paused:

- Saved documents, deletions and permission changes are not written to
  LanceDB. They wait in the queue (`outbox.pending`) and nothing is lost;
  they are written once the pause ends.
- A build or **Index every document again** does not advance either: the
  build cursor waits with the queue.
- Search results are still checked by the catalog: a document whose access
  was removed is not shown. New documents, new text and access granted
  appear only after the pause ends.
- Searches go on from the current table for `rebuild` when `manifest.kind`
  is not `columns` or `schema`. For `columns` and `schema`, searches return
  no results, with the reason `manifest_mismatch` (see
  [reasons.md](reasons.md)).
- The worker still takes the requests of the status page. **Optimize the
  table** is recorded as `scheduled` and runs after the pause ends (after a
  switch, on the new table). **Look for duplicated rows** runs during the
  pause. **Delete tables no longer used** runs during the pause; it never
  deletes the table being built.

A pause for `columns` or `schema` lasts until an administrator starts the
action it asks for: nothing starts it by itself.

## Rebuilding into a new table

A rebuild copies the rows of the current table into a new table, checks
the copy, and switches to it. Documents are not read again from the site.
Use it after an upgrade that changed the index settings, the normalization
or the normalized text columns (`manifest.kind` is `index` or `columns`).

### Before starting

**Rebuild the index into a new table** (confirmed) is refused:

| Message | Why |
|---|---|
| this process has the role none | The page was served by a process with the role `none`. |
| the index is not built yet | The build marker is not `ready`. |
| the index is being built again from empty | A build from empty has not made its table yet. |
| the table cannot be copied: build the index again from empty | `manifest.kind` is `schema`. |
| a rebuild was started already (discard a failed one first) | A rebuild is recorded, running or failed. |

Choose a time when edits can wait: nothing saved during the rebuild
reaches search results before the switch.

### While it runs

The indexing worker does one step per round, in this order:

1. It makes the new table, empty. A table of the same name left on disk
   is deleted first. If that name is the current or the previous table,
   nothing is deleted and the rebuild fails (`build_table_in_use`).
2. It copies the rows in uid order, 500 per round, and optimizes the new
   table each time 5,000 more rows were copied.
3. When every row is copied, it optimizes the new table and checks it:
   no rows outside the full-text indexes, and exactly the uids and
   generations of the current table (not only as many rows).
4. It switches (below).

The status page shows the rebuild under `rebuild`: its table number
(`seq`), its start (`started_at`), the rows copied (`copied`) and, after a
failure, `failed_reason`. Writing is paused (`writes_held` is `rebuild`,
see [When writing is paused](#when-writing-is-paused)), and both tables
are on disk.

Deleted documents are not copied: the current table keeps a marker row for
each of them, the new table does not. `rows` can therefore be lower after
the switch.

A worker that loses its lease, is stopped or dies during a step does not
fail the rebuild: the rebuild is recorded in the ZODB, and the next round
holding the lease does the step again, from the last row recorded.
Several processes may take turns.

### The switch

The switch is one ZODB transaction. In it, the new table becomes the
current one, the table that was current becomes the previous one, the
rebuild record is cleared, and the new table's version is published for
the readers. After the commit:

- the worker writes the queued documents to the new table;
- readers learn of the new table through the ZODB. A reader on another
  host that cannot see the new table's files yet answers
  `lance_unavailable` until it can; a search that had opened the old table
  finishes on it.

A table kept as previous before this switch is no longer kept: it moves
to `unused`. Only one table is kept for going back.

### Reading how it went

The line next to **Rebuild the index into a new table** (the index is
copied into table ...) says that the rebuild was recorded, not how it
ended. `rebuild` shows a rebuild while it is recorded (running or
failed); the switch and a discard clear it, so it is `null` then. How
the last one ended stays in `rebuild_last`, which keeps one only:
`outcome` (`switched`, `failed` or `discarded`), `at`, `seq` (its table
number) and, after a failure, `reason`. It is history: what happened at
`at`. Going back to the previous table, building the index again from
empty or deleting unused tables change the tables afterwards without
changing it, so read `tables` for the tables as they are now.

| `rebuild` | `rebuild_last` | It means |
|---|---|---|
| Shown, `failed_reason` empty | The one before, or `null` | It runs (writing is paused, `writes_held` is `rebuild`). |
| Shown, `failed_reason` set, warning `rebuild_failed` | `failed` | It failed: see [When a rebuild fails](#when-a-rebuild-fails); start again from **Discard the rebuild**. |
| `null` | `switched` | The last rebuild switched to the table numbered `seq`. Whether that table is still current and the table before it is kept for **Go back to the previous table** shows in `tables.active` and `tables.previous`. |
| `null` | `discarded` | The last rebuild was discarded; its table was left unused then (`tables.unused`, until **Delete tables no longer used** removes it). |
| `null` | `null` | No rebuild ended since this version was installed. |

### When a rebuild fails

The rebuild stops, the warning `rebuild_failed` is shown, and
`rebuild.failed_reason` says why:

| `failed_reason` | Why |
|---|---|
| `build_table_in_use` | The number taken for the new table names the current or the previous table. Nothing was deleted. |
| `maintenance_failed` | A step of optimizing the new table failed. |
| `unindexed_rows` | After the last optimization, the new table still held rows outside the full-text indexes. |
| `rows_differ` | The new table does not hold exactly the uids and generations of the current table. |
| another name | The type of the error raised while reading or writing the tables (for example `TableMissing`, `BackendReadError`). |

A failed rebuild does nothing more and no longer pauses writing: the
worker writes to the current table again. When `manifest.kind` is
`columns`, writing stays paused for that reason (`writes_held` changes
from `rebuild` to `columns`).

To try again: **Discard the rebuild**, then **Rebuild the index into a
new table**. The rebuild cannot be resumed from where it failed. The
failed rebuild's table is left in `unused`.

### Discarding a rebuild

**Discard the rebuild** (no confirmation) forgets a recorded rebuild,
running or failed. Writing goes on to the current table at once (unless
`manifest.kind` is `columns` or `schema`). The rebuild's table is left in
`unused`. It is refused when no rebuild is recorded.

## Going back to the previous table

**Go back to the previous table** (confirmed) makes the previous table the
current one again, and the current one the previous one; its version is
published for the readers in the same transaction. Pressing it again goes
forward again.

It is refused:

| Message | Why |
|---|---|
| there is no previous table | No switch happened, or **Stop keeping the previous table** was used. |
| a rebuild was started: discard it first | A rebuild is recorded, running or failed. |
| the previous table no longer exists | The table is not on disk. |
| the index is being built: go back once the build is done | A build of the whole index runs (**Index every document again** or **Build the index again from empty**). |
| the tables cannot be read (...) | This process could not open the LanceDB directory. |

**The table taken back did not receive the changes made since the
switch.**

A document edited since the switch is out of the search until its row is
written again: the row in the table taken back holds an older text, and
no search uses it, whatever permission change it was given later. The
periodic reconciliation writes such documents again by itself, a range of
the catalog at a time, starting at most an hour after its last pass.

A document whose permissions alone changed since the switch is not
written again by the reconciliation: its row keeps the older roles. No
older text and no one who may not see it is shown, but a user given
access since the switch does not find it until it is indexed again.

**Index every document again**, run to the end, mends both at once, and
also deletes the rows of documents deleted since the switch (the catalog
no longer has them, and the final authorization never shows them). It is
not required for safety; press it right after going back to be back to
the current state soon. A document edited since the switch is not found
until its row is written again and the readers have it; the build is one
of the ways it is written again (see below).

A document edited since the switch stays out of the search until its
row is written again and the readers have the new version: its older
text is never shown, and it is not found. What writes it is the whole
build when its cursor reaches the document, a job already waiting for
it, or a job the reconciliation queued for it (the reconciliation only
queues the job, and it does not run while a whole build runs without an
error). Documents the build reaches early come back early, later ones
later, and waiting jobs or failures change the order. The build's time
is neither the wait of each document nor a bound on it; it grows with
the documents of the site, not with the number edited.

To estimate the build's time, read `outbox.build.done` twice some
minutes apart while it runs. It counts the documents the cursor passed,
not those written: the documents per second between the two readings,
divided into the documents of the site, are a rough time only while
nothing fails or stops. When `done` does not grow, there is no estimate.
Meanwhile:

- `outbox.build` shows the build while it runs (`done`, `failed`,
  `error`) and is empty once it ended; look at `outbox.dead` too;
- with vector search on, each document the build writes goes through
  the vector queue again as it is written (`vector.pending`, see
  [vector.md](vector.md#when-the-documents-table-changes)); when the
  build ended, look at what is left in `vector.pending` and
  `vector.failed`. Vector and hybrid searches answer from the chunks
  already there meanwhile, through the same checks as every result.

The table taken back was built with the settings of the code that ran
before the switch: after going back, `manifest.kind` may show `index` or
`columns` again.

Going back also tells the readers that the table went back to older rows:
they open it again. With vector search on, the vectors are compared with
the documents again while vector and hybrid searches go on answering;
run **Index every document again** only after that (see
[vector.md](vector.md#when-the-documents-table-changes)).

## Deleting old tables

- **Stop keeping the previous table** (confirmed) forgets the previous
  table. Going back is no longer possible; the table moves to `unused`.
- **Delete tables no longer used** (confirmed) asks the worker to delete
  every table listed in `unused`: former previous tables, tables of
  discarded or failed rebuilds, the tables a build from empty replaced. It
  never deletes the current, the previous or the rebuild's table. Only
  names of exactly this site's form count: another site's tables are not
  touched, even when its key starts with this site's key.

The line next to its button gives the result: done, stopped before the
end (the worker lost its lease, was stopped or ran into a conflict; the
tables deleted so far stay deleted, ask again for the rest), or failed
with the type of the error. Look at `tables.unused` afterwards.

## Building the index again from empty

**Build the index again from empty** (confirmed) takes a new table number,
makes it the current table, forgets the previous table and any rebuild,
and starts a build of every document of the site into it. Use it when
`manifest.kind` is `schema`, or when the table is damaged
(`worker.site_blocked` names `table_damaged`).

- Searches answer `not_built` until the build is done, and **Mark the
  index ready** is refused until the worker has made the new table.
- On its next round the worker makes the new table empty (deleting a table
  of that name left on disk), then builds into it.
- The tables used before stay on disk, in `unused`.

If the worker reports `reset_target_is_previous` for the site (under
`worker.site_blocked`), the new table number named the previous table: the
worker deleted nothing and stopped writing for the site. Press **Build the
index again from empty** once more; it takes another number.

## The status page during these actions

| You want to know | Look at |
|---|---|
| Whether writing is paused, and why | The line above the warnings, `writes_held`, the warning `writes_held` |
| How far a rebuild is | `rebuild.copied`, against `rows` of the current table (`rows` also counts the markers of deleted documents, which are not copied) |
| Why a rebuild stopped | `rebuild.failed_reason`, the warning `rebuild_failed` |
| Which table answers, which is kept | `tables.active`, `tables.previous` |
| What can be deleted | `tables.unused` |
| Whether the readers follow | `published` (the table and version the writer published) and `freshness` (what this process reads) |
| Whether the worker took an action | The line next to its button; `requests.pending` and `requests.results`; the warning `request_not_taken` after a minute |
| How long documents have waited | `outbox.pending`, the oldest pending job |

The line next to each button reads:

| Line | Meaning |
|---|---|
| Asked ... seconds ago; not taken by the indexing worker yet. | The request waits for the worker's next round. |
| Last: received and scheduled by the worker | Optimizing, the duplicate scan: the worker received the request. It does not say the action succeeded; the line names the items that show it. |
| Last: done | Deleting unused tables: done. |
| Last: stopped before the end; ask again | Deleting unused tables: the worker lost its lease, was stopped or ran into a conflict. Tables deleted so far stay deleted. |
| Last: failed, ... | The type of the error that stopped the action. |
| Last: not run by this version | This version of the worker does not run the action. |

Actions that run in the request itself (all others) show their result
once, at the top of the page, after the button is pressed. The page lists
the values of the process that served it.

## The page cache of plone.app.caching

While the index is being built, a page that shows the notice "search is
being prepared" (for example a collection with no results) may be kept in
the RAM cache of plone.app.caching. When the index becomes ready:

- the process that marks it ready empties its own RAM cache after the
  commit;
- every other process (another ZEO client) empties its own RAM cache when
  it first runs a full-text search after the index became ready.

**Remaining limit**: in another process, such a page may still be served
from its RAM cache until that process runs a full-text search after the
index became ready. Requests answered from the cache run no search, so as
long as only cached pages are requested, the page can stay until it
expires from the cache. Any search that is not cached (another word,
another collection, a REST search) clears it. A shared proxy cache
(Varnish and the like) in front of Plone was not tested: answers with a
notice carry `Cache-Control: no-store` and are expected not to be kept
there.

## Memory

A process keeps one LanceDB connection and its tables' handles, shared by
its threads. Its memory grows with use: in a measurement with 100,000
synthetic rows and 8,000 searches, the increase reached 864 MiB (see
[compat/shared-backend.md](compat/shared-backend.md)). Watch the memory of
the Zope processes and restart them from time to time; restarting a
process loses nothing.

The connection is given explicit capacities for its caches of table
metadata and index details: 64 MiB each. These are settings, not
measured sizes. lancedb's own defaults are far larger (in lancedb 0.41,
6 GiB for index details and 1 GiB for metadata), and a writer that keeps
writing one document at a time grows towards them: in one run on
synthetic tables (6,000 documents, 800 single permission changes), the
writer grew from about 1.2 GiB to 2.3 GiB with the defaults and did not
shrink after the optimization; with this package's capacities it stayed
near 1.5 GiB over the same run. These are the resident sizes of that
process in that run, not a promise for a site with other documents,
models or searches.

Under a memory limit (a container or a cgroup), the writer's usage as the
limit counts it can climb near the limit: it includes file pages, among
them those of the Lance files the process maps, much of which the kernel
can take back when it needs the memory. A reading close to the limit is
not a fault by itself. Watch the anonymous memory (`anon` in the cgroup's
`memory.stat`) for growth, and the cgroup's `memory.events` (`high`,
`max`, `oom`) for the limit being hit.

### Fragments

Each write of new documents adds a small piece (a fragment) to a table;
deleting documents or writing the same one again may not add one. Every
write reads the rows it replaces across all the fragments, so with many
of them each write takes longer: in the run above, a single write went
from about 50 ms to about 250 ms as the documents table grew to about
760 fragments over 800 writes, and came back down after the
optimization. Every optimization the worker runs joins the small
fragments written since the previous one; the large fragments stay as
they are, and so do, for a while, the small ones earlier optimizations
made: a table keeps a few of them (about eight at most in our
measurements), not a growing number. It optimizes a site's
documents table and, with vector search, its chunks table, after 150
writes, after `collective.lancedb.optimize_rows` written rows, or after
an hour (see "Maintenance actions"), also when nothing has been written
since. Joining a few small fragments is cheap: in the same kind of
measurement, an optimization took well under a tenth of a second on a
table of 100,000 documents.

The status page shows the fragments of each table (`fragments`) and
warns (`fragments_high`) when they are many more than an optimization
leaves (see "Maintenance actions"). That is a hint to look, not proof
that the optimization is failing: look at its last result on the page,
and press **Optimize the table**.

After a migration that saves one document per transaction, or
permissions changed one document at a time, press **Optimize the table**
once it is done. On a site where single writes are the rule, lowering
`collective.lancedb.optimize_rows` in the control panel brings the
optimizations sooner.

### The memory allocator

Memory a process took for a while (a large write, an optimization) is
not always given back to the system by the C library's default
allocator. Running the writer process with jemalloc keeps it lower: in
the run above, about 1 GiB instead of about 1.5 GiB with this package's
cache capacities. It is optional. On Debian and Ubuntu, install the package
`libjemalloc2` and start the writer with the library preloaded, for
example in the environment of its service:

```
LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2
```

The path differs between distributions and architectures; check that
the process has the library loaded (`grep jemalloc /proc/<pid>/maps`).

## Backups

In this version, the one restore that works is the ZODB and the LanceDB
directory **together**, taken as a pair. Back up both; the ZODB holds the
queue, the build marker and the record of the tables, the directory holds
the tables.

The tables could always be built again from the site's content, but a
writer refuses a directory that does not match the one recorded in the
ZODB (see [zeo.md](zeo.md)). Restoring the ZODB alone, or losing the
directory, therefore needs the directory to be bound again: the status
page's action **Bind a new store** (every index is built again) or, when
the directory's tables are the right ones, **Adopt the directory** (see
[zeo.md](zeo.md) for which one and when).

## Periodic reconciliation

The worker compares, by itself, the rows of the table with the catalog and
with the documents' body versions: a range of 200 catalog entries per
tick, one pass after another, an hour apart. A document whose row is
missing or carries another body version is queued to be written again;
documents with work waiting or a failed job are left alone. A pass over
100,000 documents takes about 500 ticks. It needs no action; the figures
of the last pass are on the status page (`outbox.reconcile`).

## Duplicated rows

When a writer takes over a lease that expired (its holder stopped
abruptly), two writers may have written the same document. The new holder
scans the tables for uids with more than one row once, and repairs them;
the status page shows the last scan under `worker.last_duplicate_scan` and
the repairs under `worker.duplicates_repaired`.

## Not yet

- The disk space estimate and the segment counts of the full-text indexes.
