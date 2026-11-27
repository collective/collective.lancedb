# Reasons

When a full-text search cannot answer, it returns no results and says why
with a **reason**. Searches never fall back to listing every document.

## Where the reason is shown

| Entry point | What the user gets |
|---|---|
| Any search through the catalog (search page, live search, collections, add-ons calling `portal_catalog`) | No results. The response carries the header `X-Collective-Lancedb-Unavailable` with the reasons, comma-separated, and `Cache-Control: no-store`. HTML pages show a short notice below the content. |
| REST `@search` and `@querystring-search` | `503` with an error body for a reason of the kind *availability*; other reasons keep the `200` with no items. The header is set as above. These statuses may change during the beta versions. |
| REST `@lancedb-search` (see [rest-api.md](rest-api.md)) | `503` for *availability*, `400` for *syntax*, `501` for *not offered*. The error body names the reason. |

When a search finds nothing, look at the notice first, then at the header
(the browser's developer tools, or
`curl -s -o /dev/null -D - "<address of the page>"`), then
at the status page.

Each process also counts the reasons it reported; the status page shows
the counts (`reason_counts`, see [operations.md](operations.md)). The query
text, uids and result counts are never logged with a reason. This is about
searches: the indexing worker logs the uid of a document it cuts at the
chunk limit of vector search (see [vector.md](vector.md)).

## Reasons by kind

### Availability: the search could not run

| Reason | Meaning | What to do |
|---|---|---|
| `role_none` | The process has the role `none`. | Give the process the role `reader` or `writer` (see [configuration.md](configuration.md)). |
| `not_built` | The index has not been built yet, is being built, or is being built again from empty. | Wait for the build; follow it on the status page. If it does not move, check that a `writer` process is running and has served a request. |
| `build_failed` | The build stopped with an error. | Read the status page (`build_state`, `outbox.build`) and the log of the writer, fix the cause, then start the build again (action **Build the index again from empty**). |
| `store_misconfigured` | The LanceDB directory does not match the one recorded in the ZODB. | Point `COLLECTIVE_LANCEDB_URI` at the recorded directory; see [zeo.md](zeo.md). |
| `forked_after_open` | The process was forked after it had opened LanceDB. | Do not load the application before the server forks; see [zeo.md](zeo.md). |
| `lance_unavailable` | The LanceDB directory or table cannot be opened, or the site's record of its tables cannot be read. | Check the directory and its permissions; the status page lists what it could not read. |
| `lance_error` | LanceDB failed while answering. | Usually passes; if it repeats, read the log. |
| `lance_timeout` | The search took longer than it is allowed to. | Use a more specific query. |
| `incomplete` | LanceDB could not return every match, so no partial answer is given. | Use a more specific query. |
| `index_not_replaced` | `SearchableText` is not this add-on's index (only `@lancedb-search` reports it). | See [install.md](install.md). |
| `manifest_mismatch` | The table was made by a version of the add-on with other columns. | Build the index again (see [operations.md](operations.md)). |
| `chunks_not_built` | Vector and hybrid search only: the chunks of the documents are not embedded yet, or are being embedded again. | Wait. Keyword search works meanwhile. |
| `model_mismatch` | Vector and hybrid search only: the stored vectors were made with another embedding model than the one configured. | **Build the vectors again** on the status page, or configure the model they were made with. |
| `embedding_unavailable` | Vector and hybrid search only: this process cannot compute embeddings (the number of threads is not set, the model files are not in `FASTEMBED_CACHE_PATH`, or the model is still loading). | Check `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` and the model files; see [configuration.md](configuration.md). |

### Caller: the request lacked something the search needs

| Reason | Meaning | What to do |
|---|---|---|
| `acl_unreadable` | The catalog query holds the user's roles (`allowedRolesAndUsers`) in a form the index cannot read: an operator other than `or` and `and`, other keys in its record, or a suffixed key. | Pass the roles the way `searchResults` adds them. |

### Syntax: the query cannot be answered

| Reason | Meaning | What to do |
|---|---|---|
| `parse_error` | The query cannot be read (an unclosed quote or parenthesis, a lone `NOT`). | Correct the query. |
| `unsupported_syntax` | The query is read but not answered (`?`, a `*` inside a word or alone, a negation inside an OR). | See [search-behaviour.md](search-behaviour.md). |

### Notice: the answer comes with a note

| Reason | Meaning | What to do |
|---|---|---|
| `stale_index` | The process has not yet picked up a version of the table that the writer published a while ago; the results may miss recent changes. | Usually passes. If it stays, check the writer and the reader's access to the directory. |

### Not offered: the site does not offer this kind of search

| Reason | Meaning | What to do |
|---|---|---|
| `vector_not_installed` | Vector and hybrid search only: the extra `[vector]` is not installed in this process. | Install `collective.lancedb[vector]` (see [vector.md](vector.md)), or use keyword search. |
| `vector_disabled` | Vector and hybrid search only: vector search is turned off for the site (`collective.lancedb.vector_enabled`). | Turn it on, or use keyword search. |
