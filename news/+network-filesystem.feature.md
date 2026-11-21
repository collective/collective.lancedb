The LanceDB directory may be on a network file system (for example Amazon
EFS): the worker no longer refuses to write there. On a network file system,
exactly one process has the role `writer`, and a new writer is started only
after the previous one has stopped (see `docs/zeo.md`). The worker logs
whether the previous holder gave the lease back when it takes the lease.
