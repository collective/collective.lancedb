A vector or hybrid search with more tokens than the embedding model takes
is answered: the model embeds the beginning of the query. `@lancedb-search`
no longer answers `503` with the reason `query_too_long`, which is gone,
and the search page no longer falls back to the keyword results for it.
