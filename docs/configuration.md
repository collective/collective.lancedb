# Configuration

There are two kinds of settings: environment variables, read once by each
Zope process when it starts, and registry records, changed in Site Setup
(**LanceDB search**, `@@lancedb-controlpanel`) and read while the site
runs.

| Name | Kind | Type | Default | Where it is needed |
|---|---|---|---|---|
| `COLLECTIVE_LANCEDB_ROLE` | environment | `writer`, `reader` or `none` | `writer` | every Zope process |
| `COLLECTIVE_LANCEDB_URI` | environment | absolute path (a local disk or a network file system, see [zeo.md](zeo.md)) | the directory recorded in the ZODB, or `<client home>/lancedb` before anything is recorded | every process with the role `writer` or `reader` |
| `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` | environment | whole number, 1 or more | not set: nothing is embedded | the writer and every process that answers vector or hybrid searches |
| `collective.lancedb.retention_seconds` | registry | integer, seconds | 900 | the writer |
| `collective.lancedb.optimize_rows` | registry | integer, rows | 1000 | the writer |
| `collective.lancedb.vector_enabled` | registry | on or off | off | the writer and every process that searches |
| `collective.lancedb.vector_model` | registry | the id of an embedding model | `intfloat/multilingual-e5-small` | the same processes |
| `collective.lancedb.site_search_mode` | registry | `keyword` or `hybrid` | `keyword` | every process that answers the search page |
| `collective.lancedb.site_search_require_text` | registry | on or off | off | every process that answers the search page |
| `FASTEMBED_CACHE_PATH` | environment | absolute local path | not set: a temporary directory | the writer and every process that answers vector or hybrid searches (read by the embedding library) |

## Setting the environment variables

Each Zope process reads them from its environment. Some ways to give them:

- In `zope.conf`, for the process it configures:

  ```
  <environment>
    COLLECTIVE_LANCEDB_ROLE writer
    COLLECTIVE_LANCEDB_URI /var/lib/plone/lancedb
  </environment>
  ```

- With buildout (`plone.recipe.zope2instance`), the part's
  `environment-vars`, one `NAME value` per line; it writes that section.
- With systemd, `Environment=COLLECTIVE_LANCEDB_ROLE=writer` in the
  service, or an `EnvironmentFile=`.
- In a container, `docker run -e COLLECTIVE_LANCEDB_ROLE=writer ...`, or
  `environment:` in a compose file.

`<client home>` below is the `clienthome` of `zope.conf`, usually the
`var` directory of the instance.

## `COLLECTIVE_LANCEDB_ROLE`

- `writer`: the process takes part in writing. With the directory on a
  local disk, several processes of that host may have this role; one of
  them at a time holds the lease and writes. With the directory on a
  network file system, exactly one process has it (see [zeo.md](zeo.md)).
  The process also answers searches.
- `reader`: the process answers searches from the tables and never writes.
- `none`: the process neither searches nor writes. Every full-text search
  in it returns no results with the reason `role_none`. Use it for processes
  that must not touch LanceDB, for example scripts that do not search.

A value that is not one of the three stops the process at start-up, rather
than falling back to a role it was not given.

## `COLLECTIVE_LANCEDB_URI`

The directory of the LanceDB tables: an absolute path, on a local disk or
on a mounted network file system (see [zeo.md](zeo.md)). URLs and object
stores (`s3://...`) stop the process at start-up. When the variable is not set, the directory recorded in the ZODB
by the first writer is used, so processes on the same host share one
directory without naming it.

## `COLLECTIVE_LANCEDB_EMBEDDING_THREADS`

The number of threads used to compute embeddings on this host, for the
writer's embedding and for the queries of vector and hybrid searches (see
[vector.md](vector.md)).

There is no default, because the right number depends on the host: when
the variable is not set, or set to an empty value, nothing is embedded. A
value that is not a whole number of at least 1 is a configuration error:
the process does not start, as with a misspelt role, so that a typing
mistake does not quietly turn vector search off.

## `collective.lancedb.retention_seconds`

How long the files of old table versions are kept after a maintenance run.
A process that reads the tables may still be reading an older version; the
value cannot be lower than 300 seconds, nor lower than the time a reader
may keep an old version (its refresh interval plus its grace, plus 60
seconds; 210 seconds with the default values). A lower value is refused
when the form is saved. Readers on another host, through a network file
system, may keep an old version longer: keep a margin above that bound.

## `collective.lancedb.optimize_rows`

The table is optimized after this many rows were written. The lowest
accepted value is 100. Rows that waited outside the full-text indexes for
an hour are optimized as well, however few they are (a built-in value, not
a setting).

## `collective.lancedb.vector_enabled`

Turns vector and hybrid search on for the site (see
[vector.md](vector.md)). Turning it on makes the indexing worker embed the
documents, on hosts that have the extra `[vector]` installed and
`COLLECTIVE_LANCEDB_EMBEDDING_THREADS` set. Turning it off stops the
embedding; what is written meanwhile is embedded when it is turned on
again.

## `collective.lancedb.site_search_mode`

How the site's search page (`@@search`) ranks its results. `keyword` is
the full-text ranking. `hybrid` fuses the full-text and the vector
rankings when vector search is available, and falls back to the
full-text ranking otherwise (see [vector.md](vector.md), "The search
page"). It applies to results sorted by relevance only; live search,
collections and plone.restapi's `@search` and `@querystring-search` keep
the full-text ranking (`@lancedb-search` has its own `mode`).

## `collective.lancedb.site_search_require_text`

Whether the site's search page (`@@search`) asks for words instead of
searching when it is given none. Off: the page searches as Plone's does;
without words it lists everything the form allows. On: when the search
text is empty once Plone has tidied it (Plone's search page turns `?`,
`-`, `+` and `*` into spaces and drops empty quotes, so `-` or `""` is
empty) **and** the visitor chose no filter, the page does not search;
its count line says "Enter the words to search for." (translated where
a translation exists), the count badge and Plone's "No results were
found." under it are hidden.

A filter chosen by the visitor is still searched without words, as
before: a tag (the tag links of documents open the search page with the
tag and no words), a location (`path`), some of the content types, a
date after "ever", or another catalog index given in the address. The
search form's own values are not a filter: every content type checked,
"ever" in "New items since", the sort order and the paging. How a filter
is told from the form's own values is
[`has_visitor_filter`](vector.md#telling-a-filter-from-the-forms-own-values).

Words of spaces only and empty words differ when a filter is given: with
empty words the page lists what the filter finds; with spaces only, the
spaces are passed to the search as Plone passes them, and nothing is
found. A page or link of your own that sends a filter without words
should send the words empty.

The setting applies while the page is rendered only: code that calls the
view's `results()` itself is answered as before. Live search and the
REST searches are not changed. In a language without a translation of
the sentence it is shown in English.

## `collective.lancedb.vector_model`

The id of the embedding model, spelt exactly as it is registered. The
settings form accepts `intfloat/multilingual-e5-small` and, in a process
with the extra `[vector]` installed, the models the embedding library lists
itself; other ids are refused. A value written to the registry in another
way is not checked when it is saved; an id that is not known is then
treated as "no model": nothing is embedded with it.

Vectors of two models are never mixed. After the model is changed, the
stored vectors no longer fit it: nothing is embedded and vector search
answers `model_mismatch` until the vectors are rebuilt.
