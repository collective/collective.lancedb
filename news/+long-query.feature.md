A vector or hybrid search with more tokens than the embedding model takes
is answered: the model's tokenizer cuts the query to the model's limit,
and with the default model the beginning is kept. `@lancedb-search` no
longer answers `503` with the reason `query_too_long`, which is gone, and
the search page no longer falls back to the keyword results for it.
