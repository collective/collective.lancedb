# Operations

## The status page

`@@lancedb-status` at the site root, for users with the permission
`collective.lancedb: Manage search` (Manager and Site Administrator). It is
also linked from the settings, Site Setup, **LanceDB search**. Opening the
page only reads.

It lists, for the process that served the page:

| Item | What it shows |
|---|---|
| `worker` | This process's role and, in a writer, its worker: whether it runs and holds the lease, why it does not write (`blocked_reason`), the check of the LanceDB directory (`store`), the lancedb and pylance versions (`compat`), counters of conflicts, slow writes and skipped jobs, the last duplicate scan. `writer_id` holds the host name. |
| `lease` | Who holds the lease, and until when. |
| `outbox` | Jobs waiting (`pending`), jobs that failed for good (`dead`), the oldest waiting job, and the progress of a build (`build`). The counts include unpublished content. |
| `index_type`, `build_state` | The type of `SearchableText`, and the build marker (`not_built`, `building`, `ready`, `failed`). |
| `freshness`, `published` | The table version this process reads, and the one the writer published. |
| `tables`, `rows`, `unindexed_rows` | The table names in use and not in use, rows (including deleted documents kept as markers), rows not yet in the full-text indexes. |
| `manifest` | The versions of the code that built the table, and which ones differ from the running code. |
| `writes_held`, `rebuild`, `requests` | Why writing is paused, the state of a rebuild, maintenance actions asked for and their results. |
| `settings` | The registry settings and the lowest retention readers need. |
| `reason_counts` | How many times this process reported each reason (see [reasons.md](reasons.md)). |

An item that cannot be read is listed under **Could not be read**; the rest
of the page is still shown. The page never shows uids, document text or
user names.

## Warnings

| Warning | Meaning |
|---|---|
| `manifest_missing` | The site has no record of the code that built its table (installed before the record existed, or never built). It is recorded at the end of the next build. |
| `manifest_broken` | The record of the table cannot be read; searches answer `lance_unavailable`. |
| `rebuild_needed` | The table was built with other index settings, normalization or text extraction than the running code. Searches go on; **Rebuild the index into a new table** or, for the text extraction alone, **Index every document again** brings it up to date. |
| `schema_mismatch` | The table's columns differ from the running code's. Searches return no results, with the reason `manifest_mismatch`, and writing is paused. `manifest.kind` says which columns: `columns` (the normalized copies of the text) is fixed by **Rebuild the index into a new table**; `schema` (the document columns) by **Build the index again from empty**. |
| `writes_held` | Writing to the table is paused (`writes_held` says why); saved documents wait in the queue. |
| `rebuild_failed` | A rebuild stopped (`rebuild.failed_reason` says why). Writing goes on to the current table; **Discard the rebuild**, then start again. |
| `orphan_tables` | Numbered tables of this site exist although the site has no record of them. |
| `unverified_pair` | The installed lancedb and pylance versions are not a pair that was checked together, though each is in the supported range. The process also logs it once at start-up (a warning). |
| `pair_out_of_range` | A version is outside the supported range; this process does not write. The process also logs it once at start-up (an error). |
| `pair_differs_from_writer` | This process has another lancedb and pylance pair than the writer recorded when it bound the directory (`pair` shows both): hosts with different versions open the same tables. Searches go on. The first search of the process also logs it once. Install the same versions on every host. |
| `writer_blocked` | The worker of this process does not write (`worker.blocked_reason`, or this site in `worker.site_blocked`). |
| `keepalive_exceeded` | A long maintenance step held the lease longer than allowed. |
| `retention_below_reader_bound` | `collective.lancedb.retention_seconds` is below what readers need. |
| `segments_high` | A full-text index has many segments; an optimization merges them. Not shown in this version: the segment counts cannot be read yet. |
| `reader_stale` | This process reads an older version of the table than the writer published, for longer than the grace. Waiting a little longer (`catching_up`) is not a warning. |
| `duplicates_found` | The last duplicate scan found uids with more than one row. |
| `outbox_dead` | Some jobs failed for good; **Retry failed jobs** queues them again. |
| `request_not_taken` | A maintenance action asked for a minute ago or more has not been taken by a worker: no writer is running. |
| `composite_index_hides_acl` | A composite catalog index includes `allowedRolesAndUsers` and takes that key out of the query before the full-text index sees it. Results are still checked by the catalog, so nothing is shown that should not be, but LanceDB returns more candidates. Remove `allowedRolesAndUsers` from the composite index. |
| `index_not_replaced` | The add-on is installed but `SearchableText` is not its index. |
| `role_none` | This process has the role `none`. |

## After upgrading the add-on

Open the status page and look at `rebuild_needed`, `schema_mismatch` and
`writes_held`. While `writes_held` is shown, saved documents are not
written to the table until an administrator starts the action it asks for.
`CHANGES.md` says which versions need the table to be built again.

## Maintenance actions

The actions are buttons on the status page. Those marked as confirmed need
the **Confirm** box ticked. They change the site's records only; anything
written to LanceDB is written by the indexing worker afterwards. Actions
that the worker runs are only asked for: it takes them on its next round.

| Action | What it does | Confirm |
|---|---|---|
| **Optimize the table** | Asks the worker to optimize the table now. | no |
| **Look for duplicated rows** | Asks the worker to scan the table for duplicated uids. | no |
| **Delete tables no longer used** | Asks the worker to delete this site's numbered tables that are neither the current one, the previous one kept for going back, nor one being built. | yes |
| **Index every document again** | Queues every document; the table and the build marker stay. Does nothing while a build runs. | yes |
| **Build the index again from empty** | Starts a new, empty table under a new number and builds it. Searches answer `not_built` until it is done. The old tables stay until **Delete tables no longer used**. Use it when the columns changed or the table is damaged. | yes |
| **Mark the index ready** | Declares the index ready by hand (refused while a table is built from empty). | yes |
| **Retry failed jobs** | Queues the failed jobs again, up to 1,000 at a time. | no |
| **Stop keeping the previous table** | Forgets the table kept for going back after a rebuild. | yes |
| **Rebuild the index into a new table** | Copies the current table into a new one and switches to it (see below). Saved documents wait until the switch. | yes |
| **Discard the rebuild** | Forgets a rebuild, running or failed. Its table is left for **Delete tables no longer used**. | no |
| **Go back to the previous table** | Makes the table kept after the last switch the current one again. | yes |

The status page shows what the worker did with each request under
`requests`. For optimizing and the duplicate scan it is `scheduled`: the
worker received the request, which does not say the action succeeded. For
deleting unused tables it is `done`, `interrupted` (the worker lost its
lease, was stopped or ran into a conflict; ask again), or the type of the
error that stopped it.

## Rebuilding into a new table

A rebuild brings the table up to date after an upgrade that changed the
index settings or the normalization (`rebuild_needed`). It copies the
rows of the current table; documents are not read again. It also fixes
`schema_mismatch` when `manifest.kind` is `columns`: the copy reads the
document columns only, and the new table gets the code's columns. It is
refused until the index is built, while a table is built from empty, and
when `manifest.kind` is `schema` (use **Build the index again from empty**
instead).

While it runs:

- The indexing worker copies the rows in uid order, 500 per round, into a
  new numbered table, and optimizes the new table every 5,000 rows.
- Searches answer from the current table, except when `manifest.kind` is
  `columns`: then they return no results (`manifest_mismatch`) until the
  switch.
- Saved documents, deletions and permission changes are not written:
  they wait in the queue (`writes_held` is `rebuild`, with the seconds
  since the start). Results are still checked by the catalog, so a
  document whose access was removed is not shown; new documents and
  access granted appear after the switch.
- Both tables are on disk.

When every row is copied, the worker optimizes the new table and checks
that it holds no rows outside the indexes and exactly the uids and
generations of the current table (not only as many rows). Then it
switches in one transaction: the new table answers, the old one is kept
as the previous table, and the queued documents are written to the new
table. Readers follow the switch through the ZODB.

If a check or a step fails, the rebuild stops with `rebuild_failed`, and
writing goes on to the current table. **Discard the rebuild** and start
again. A worker that loses its lease in the middle does not fail the
rebuild: the next one goes on from where it stopped.

**Go back to the previous table** is refused while a rebuild is recorded
(running or failed: discard it first) and when the previous table no
longer exists. The table taken back did not receive the edits made since
the switch: use **Index every document again** afterwards. It is not done
by itself.

Old tables are never deleted by themselves. **Stop keeping the previous
table**, then **Delete tables no longer used**, removes the previous table;
the latter also removes the tables of discarded rebuilds.

The worker optimizes the table by itself after
`collective.lancedb.optimize_rows` written rows, or when rows have waited
outside the full-text indexes for an hour (the default), also on a site
with no other work.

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

## Backups

In this version, the one restore that works is the ZODB and the LanceDB
directory **together**, taken as a pair. Back up both; the ZODB holds the
queue, the build marker and the record of the tables, the directory holds
the tables.

The tables could always be built again from the site's content, but a
writer refuses a directory that does not match the one recorded in the
ZODB (see [zeo.md](zeo.md)). Restoring the ZODB alone, or losing the
directory, therefore needs the directory to be bound again, and that is
not yet offered as a documented command.

## Duplicated rows

When a writer takes over a lease that expired (its holder stopped
abruptly), two writers may have written the same document. The new holder
scans the tables for uids with more than one row once, and repairs them;
the status page shows the last scan under `worker.last_duplicate_scan` and
the repairs under `worker.duplicates_repaired`.

## Not yet

- The disk space estimate and the segment counts of the full-text indexes.
