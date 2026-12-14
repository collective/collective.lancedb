The connection's cache of index details may hold 256 MiB instead of
64 MiB; the cache of table metadata stays at 64 MiB. On a synthetic site
of 100,000 documents, 64 MiB was full and made vector search slower than
with lancedb's defaults, and 256 MiB was not slower in any search. A
process that uses more index details can hold up to 192 MiB more than
before.
