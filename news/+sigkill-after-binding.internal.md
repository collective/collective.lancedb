The ZEO test that kills a writer with SIGKILL kills it only once the store's
binding is committed. Killed between writing the marker and committing the
record, the writer left a marker without a record, so the other writer never
took over: the test failed when the binding took longer than the second it
waited before the kill. A writer mode that slows the binding checks it.
