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
| `rebuild_needed` | The table was built with other index settings, normalization or text extraction than the running code. Searches go on; a rebuild (not yet available) or, for the text extraction alone, **Index every document again** brings it up to date. |
| `schema_mismatch` | The table's columns differ from the running code's. Searches answer `manifest_mismatch` and writing is paused. Use **Build the index again from empty**. |
| `writes_held` | Writing to the table is paused (`writes_held` says why); saved documents wait in the queue. |
| `rebuild_failed` | A rebuild stopped with an error. |
| `orphan_tables` | Numbered tables of this site exist although the site has no record of them. |
| `unverified_pair` | The installed lancedb and pylance versions are not a pair that was checked together, though each is in the supported range. |
| `pair_out_of_range` | A version is outside the supported range; this process does not write. |
| `writer_blocked` | The worker of this process does not write (`worker.blocked_reason`, or this site in `worker.site_blocked`). |
| `keepalive_exceeded` | A long maintenance step held the lease longer than allowed. |
| `retention_below_reader_bound` | `collective.lancedb.retention_seconds` is below what readers need. |
| `segments_high` | A full-text index has many segments; an optimization merges them. |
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
the **Confirm** box ticked. Actions that touch LanceDB are only asked for:
the indexing worker runs them on its next round.

| Action | What it does | Confirm |
|---|---|---|
| **Optimize the table** | Asks the worker to optimize the table now. | no |
| **Look for duplicated rows** | Asks the worker to scan the table for duplicated uids. | no |
| **Delete tables no longer used** | Asks the worker to delete this site's tables that are neither active nor kept. | yes |
| **Index every document again** | Queues every document; the table and the build marker stay. | yes |
| **Build the index again from empty** | Starts a new, empty table under a new number and builds it. Searches answer `not_built` until it is done. The old tables stay until deleted. Use it when the columns changed or the table is damaged. | yes |
| **Mark the index ready** | Declares the index ready by hand (refused while a table is built from empty). | yes |
| **Retry failed jobs** | Queues the failed jobs again. | no |
| **Stop keeping the previous table** | Forgets the table kept for going back after a rebuild. | yes |

Rebuilding into a new table while the current one keeps answering, and
going back to the previous table, are not yet available.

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

Back up the ZODB and the LanceDB directory separately. The ZODB holds the
queue, the build marker and the record of the tables; the directory holds
the tables, which can always be built again from the site's content. A
writer refuses a directory that does not match the one recorded in the
ZODB (see [zeo.md](zeo.md)), so restoring one without the other needs the
directory to be bound again, which is not yet offered as a documented
command.

## Not yet

- Rebuild into a new table, rollback, and cleaning up old tables after a
  rebuild.
- The disk space estimate and the segment counts of the full-text indexes.
