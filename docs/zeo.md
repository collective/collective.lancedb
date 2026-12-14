# ZEO, the writer and the readers

## Examples

What to set on each process
([configuration.md](configuration.md#setting-the-environment-variables)
shows where):

| Setup | Process | `COLLECTIVE_LANCEDB_ROLE` | `COLLECTIVE_LANCEDB_URI` |
|---|---|---|---|
| All Zope clients on one host, the directory on its local disk | every Zope client | `writer` | the same directory, for example `/var/lib/plone/lancedb` |
| | scripts that do not search | `none` | |
| Clients on several hosts, the directory on a network file system | one Zope process | `writer` | the mounted directory, the same on every host |
| | every other Zope process | `reader` | the same |
| | scripts | `none` (`reader` for one that searches) | the same |

**On a network file system, set the role on every process.** The default
role is `writer`: a script or a process started by hand without a role
becomes a second writer (see [Where the writer runs](#where-the-writer-runs)).

Name the directory with `COLLECTIVE_LANCEDB_URI` from the start. The
first writer records the directory it used in the ZODB; pointing a
process at another one later stops its worker (`worker.store` on the
status page says why) until the directory is bound again (below).

The worker starts with the first request a writer process serves. After
each restart, send one request to every writer process, directly rather
than through the load balancer, also to a writer that takes no traffic.

The same holds with RelStorage instead of ZEO: the add-on keeps its queue,
its lease and its records in the ZODB, whatever its storage, and every
Zope process connected to it is a client as above. RelStorage was not
tested.

## Roles

Every Zope process has a role, set with `COLLECTIVE_LANCEDB_ROLE` (see
[configuration.md](configuration.md)): `writer` (the default), `reader` or
`none`.

- Text reaches LanceDB through an indexing queue (the outbox) kept in the
  ZODB. Saving a document only records a job there, in the same
  transaction; the LanceDB tables are written later by the indexing worker.
- The worker is a thread of each `writer` process. Only one worker writes at
  a time: the one that holds the **lease**, a record in the ZODB with an
  owner and an expiry. The others wait. A process that stops normally (on
  exit or `SIGTERM`) gives the lease back as soon as its current round of
  writing ends (usually a few seconds; it waits at most 30 seconds), and
  another writer takes it on its next round. When the holder stops abruptly, or its host does,
  another writer takes the lease after it has expired; the default term is
  60 seconds.
- The lease is a best effort, not a lock: two writers may, in rare cases,
  write the same job twice. Rows carry the generation of the object they
  were written from, and the write itself checks the stored row: a row of
  the documents table is never replaced by an older generation, also when
  a writer that lost the lease goes on and writes what it prepared before
  a newer writer wrote. Such a write ends as skipped
  (`worker.skipped_stale` on the status page).
- Several `writer` processes waiting for the lease are for a directory on
  a local disk. On a network file system, run exactly one `writer` process
  (see below).

## Where the writer runs

The LanceDB directory is on a local disk of the writer's host, or on a
network file system (for example Amazon EFS). The worker does not refuse
either; what is tested on a network file system is listed under
[File systems](#file-systems).

On a **local disk**, several `writer` processes of that host may share the
directory: one holds the lease and writes, the others wait (see above).

On a **network file system**, the rules are stricter, whatever the number
of hosts:

- Exactly one process has the role `writer`. Every other process that uses
  the directory has the role `reader` (or `none`), including processes of
  other services and processes started by hand (maintenance, copies).
  Count processes, not hosts or containers: two Zope processes in one
  container are two processes. The lease does not prevent two writers
  here: a writer that stalls after checking its lease and comes back after
  another took it over still writes, and waiting writers on a network file
  system were not tested.
- Start a new writer only after the previous writer process has **stopped**
  (not just been asked to stop). This holds for deployments, rollbacks and
  replacements after a failure, whether a person or a deployment tool
  starts it.
  - With a container service, keep the writer in a service that is stopped
    before it is started again, or in a service of its own; never in a
    service whose deployments run old and new containers side by side.
    Searching processes (`reader`) may stay in such a service.
  - The service settings alone may not guarantee the order. An example of
    settings meant for it, on Amazon ECS: `desiredCount=1`,
    `minimumHealthyPercent=0` and `maximumPercent=100`. If you cannot rely
    on them, scale the writer service to 0, wait until the old task is
    stopped, then scale it back to 1.
  - Give the writer time to stop: on `SIGTERM` it gives the lease back
    after its current round of writing, waiting at most 30 seconds. Set the
    stop timeout above that (on ECS, `stopTimeout`), or the next writer
    waits for the lease to expire (60 seconds).
  - When the new writer takes the lease, it logs
    `this process took the writer lease (previous holder: none)`;
    `expired` instead of `none` means the previous writer did not give the
    lease back: it stopped abruptly, or it has not stopped. Check that it
    is gone. (`self` appears when a process takes back its own lease after
    losing hold of it; it says nothing about a previous writer.)
- Mount the directory read-only for processes that do not write, where you
  can: a process that was not given the role `reader` then does not become
  a writer (`not_writable`).
- Do not run a copy of the ZODB (a restored backup, a staging site) against
  the same directory: the copy has the same store record and its own
  lease. Give it its own directory, or mount this one read-only and set
  the role `reader` or `none`.

The same checks apply on both:

- The first writer records the directory in the ZODB together with a marker
  file in the directory. Before taking the lease, a writer checks that the
  marker matches the record; a process pointed at another directory (an
  empty disk, a forgotten mount, an old copy) does not become the writer.
  The status page shows the result of this check under `worker.store`.
- When the check fails, the process still starts and serves pages,
  including the status page; only its worker does not write. Binding the
  site again is an action on the status page, in a `writer` process, and
  nothing else does it (the check is never relaxed on its own):
  - **Bind a new store** (`store_rebind_new`): the directory was lost, or
    its marker is missing (`store_marker_missing`), or it belongs to
    another store (`store_id_mismatch`) whose tables you do not want. A new
    store id is written, and every site builds its index again from the
    beginning, in the same commit.
  - **Adopt the directory** (`store_adopt`): the directory's tables are the
    right ones (`store_id_mismatch` after restoring a copy, or a directory
    with tables but nothing recorded, `store_unbound_nonempty`). Its id is
    recorded and the tables are kept; no build starts. This is also the
    action when the first writer stopped while binding the store: it
    wrote the marker, but the record was never committed
    (`store_marker_without_binding`). Check first that the directory is
    this site's and not another ZODB's.
  - The action takes the writer lease for this process's worker first.
    While another process holds a valid lease it is refused
    (`lease_held`): if that process writes normally, act there instead;
    after a process was stopped without giving the lease back, wait for the
    lease to expire (60 seconds by default) and press again. If the action
    fails on a conflict, press it again.
  - It is also refused while this process's worker is stopped for a reason
    other than the directory (`worker_blocked`: `worker.blocked_reason`
    names it, for example a directory it cannot write): binding again
    would start every build over with nobody able to write it. Remove what stops the worker first, restart the process if
    needed, then press again.
  - Keep the ZODB and the directory together all the same (see
    [operations.md](operations.md)): binding a new store builds every
    index again.

## File systems

The tests and the measurements of this project ran on local disks of
Linux hosts and in CI containers; the file system types were not recorded.
Network file systems are not refused, but none has been tested yet: delays,
errors and the behaviour of maintenance on them are not known. The status
page shows the file system type of the directory under
`worker.store.filesystem`.

## After a host stops

- The writer's host stops: another `writer` process takes the lease after
  it expires and goes on from the queue in the ZODB. On a local disk, that
  is a waiting writer of the same host once it is back, or a writer on a
  host given the same directory. On a network file system, start the new
  writer only after the previous one has stopped (see
  [Where the writer runs](#where-the-writer-runs)). Writes that were
  in progress are written again; after taking over an expired lease, the
  new writer scans for duplicated rows (see
  [operations.md](operations.md)).
- Jobs are kept in the ZODB, so nothing saved is lost: the queue is
  written in the transaction that saved the document.

## Readers

A process with the role `reader` (or a `writer` that does not hold the
lease) answers searches from the tables without writing.

- It opens a version of the table and keeps reading it until it picks up
  a newer one. Before a search, it compares its version with the one the
  writer published in the ZODB, and picks up the newer one when the
  published version is ahead (at most once a second), and every 30 seconds
  (the default refresh interval) in any case.
- When a reader is still behind the published version 120 seconds (the
  default grace) after it learned of it, searches still answer, with the
  notice `stale_index`.
- So a saved document appears in searches once the worker has written it
  (this depends on the length of the queue) and, in another process, once
  that process has picked up the new version, which happens with its next
  search. No overall upper bound is promised; the parts that have one are
  the reader's: it picks up a published version within the refresh
  interval (30 seconds) of its last refresh, and reports `stale_index`
  after the grace (120 seconds).

Readers on **another host** than the writer read the directory through a
network file system. They pick up versions as above, but the file system
adds its own delay (attribute caching, for example), and that part is not
bounded: `stale_index` still appears after the grace. When a file of the
version a reader has open disappears (a maintenance run removed it, or the
file system reports a stale file handle), the read is tried once again on
a newer version. This was not tested yet (see
[File systems](#file-systems)).

## Processes forked after LanceDB was opened

LanceDB is not used again in a process forked after it opened LanceDB (in
a measurement, forked children hung; see
[compat/shared-backend.md](compat/shared-backend.md)). Such a process
answers searches with the reason `forked_after_open` and runs no worker.
Do not load the application before a server forks its workers (for
example, do not use gunicorn's `--preload`).
