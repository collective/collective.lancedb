# Vector and hybrid search

With the extra `[vector]` installed and `collective.lancedb.vector_enabled`
on, the `mode` values `vector` and `hybrid` of
[`@lancedb-search`](rest-api.md) rank documents by meaning, or merge that
ranking with the keyword ranking. Without the extra they answer `501` with
the reason `vector_not_installed`; with the setting off, `501` with
`vector_disabled`. The other reasons they answer are in
[reasons.md](reasons.md).

The guide to installing the extra, the model and the settings follows with
the indexing side of vector search.
