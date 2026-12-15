The connection's cache of index details may hold 256 MiB instead of
64 MiB; the cache of table metadata stays at 64 MiB. On a synthetic site
of 100,000 documents, 64 MiB was full and made vector search slower than
with lancedb's defaults, and 256 MiB was not slower in any search. The
writer's measurement came out as "keep 64 MiB" by its rule set
beforehand, but its writer of 6,000 documents never filled 64 MiB, so it
does not show a writer that uses more. In each process, the cache may
hold up to 192 MiB more than before; this limits what the cache counts,
not the process's memory, which was not measured with a full cache.
