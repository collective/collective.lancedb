# ZEO, the writer and the readers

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
  were written from, so an older write never replaces a newer one.

## Where the writer runs

- The LanceDB directory must be on a **local disk of one host**, the host
  of the writer processes. On a network file system (NFS, CIFS, SSHFS and
  others) the worker does not write, and the status page shows
  `worker.blocked_reason` as `network_filesystem`: two hosts writing the
  same directory would break the tables.
- The first writer records the directory in the ZODB together with a marker
  file in the directory. Before taking the lease, a writer checks that the
  marker matches the record; a process pointed at another directory (an
  empty disk, a forgotten mount, an old copy) does not become the writer.
  The status page shows the result of this check under `worker.store`.
- Binding the site to another directory (keeping the directory's tables,
  or starting a new store whose tables are built again) exists in the code
  but is not yet offered as a documented command. Until it is, a site
  whose directory was lost or restored on its own cannot be bound again;
  keep the ZODB and the directory together (see
  [operations.md](operations.md)).

## File systems

The tests and the measurements of this project ran on local disks of
Linux hosts and in CI containers; the file system types were not recorded.
No network or cluster file system was tested, and the worker does not
write to one it recognises (see above).

## After a host stops

- The writer's host stops: another `writer` process (on the same host,
  once it is back, or on a host given the same directory) takes the lease
  after it expires and goes on from the queue in the ZODB. Writes that were
  in progress are written again; a scan for duplicated rows follows (see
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

Readers on **another host** than the writer, through a shared file system,
are outside what is supported: this was not tested. Run readers on the
writer's host, or send searches to the writer's processes.

## Processes forked after LanceDB was opened

LanceDB is not used again in a process forked after it opened LanceDB (in
a measurement, forked children hung; see
[compat/shared-backend.md](compat/shared-backend.md)). Such a process
answers searches with the reason `forked_after_open` and runs no worker.
Do not load the application before a server forks its workers.
