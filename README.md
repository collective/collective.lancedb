# collective.lancedb

A Plone add-on that replaces the `SearchableText` index of `portal_catalog`
with a full-text index backed by [LanceDB](https://lancedb.com/). The text
leaves the ZODB; Plone's search entry points (the search page, live search,
collections, the REST `@search` service, add-ons calling the catalog) keep
working through the index.

**Beta.** Read the beta notes below before trying it on a real site.

## Why use it

- **Keyword search in many languages.** Words are found by Unicode word
  boundaries, so Japanese and other text without spaces is split into
  words; titles and descriptions also match parts of words.
- **The text leaves the ZODB.** The full-text index lives in a directory
  of LanceDB tables instead of the ZODB.
- **Search by meaning, if you want it.** With the extra `[vector]`
  (Plone 6.2), the REST service `@lancedb-search` ranks by meaning or
  mixes both rankings, and the site's search page can use the mixed
  ranking.
- **Nothing is shown that the catalog would not show.** Authorization,
  paths, types, dates and sorting stay in ZCatalog, and every result is
  checked again by the catalog's restricted search.

## When it is not for you

- Sites whose `SearchableText` is already served by another engine (for
  example collective.solr): the index is not replaced there.
- Hosts other than Linux, and LanceDB tables on an object store: neither
  is supported or tested.
- Sites that rely on prefix search (`word*`) or wildcards; see
  the differences from Plone's own index below.

## Quick start

```
pip install collective.lancedb==1.0.0b3 -c https://dist.plone.org/release/<plone version>/constraints.txt
```

1. Restart Zope and activate **collective.lancedb** in Site Setup, Add-ons.
2. Open any page of the site: the first request starts the indexing
   worker, which builds the index while the site stays usable.
3. Wait until `@@lancedb-status` at the site root shows the build as
   `ready`. **Until then, every full-text search returns no results** and
   says why (`not_built`).

The details, for several Zope processes or a network file system too, are
in [docs/install.md](https://github.com/collective/collective.lancedb/blob/main/docs/install.md)
and [docs/zeo.md](https://github.com/collective/collective.lancedb/blob/main/docs/zeo.md).

## Trying vector and hybrid search

On Plone 6.2, install the extra (`collective.lancedb[vector]==1.0.0b3`),
download the model, turn on **Vector and hybrid search** in Site Setup,
LanceDB search, and wait until every document is embedded. Keyword search keeps
working meanwhile. By default only `@lancedb-search` uses the new
rankings; with **Ranking of the search page**
(`collective.lancedb.site_search_mode`) set to `hybrid`, the search page
does too. Live search, collections and plone.restapi's
`@search` stay keyword searches. The steps are in
[docs/vector.md](https://github.com/collective/collective.lancedb/blob/main/docs/vector.md).

## Differences from Plone's own index

The index answers the same `SearchableText` queries as `ZCTextIndex`,
with a few differences
([docs/search-behaviour.md](https://github.com/collective/collective.lancedb/blob/main/docs/search-behaviour.md)):

- There is no prefix search: in `word*` the `*` is ignored. Wildcards
  inside or instead of a word (`wor?`, `wo*rd`) are refused.
- A query it cannot answer returns no results with a reason; it never
  falls back to listing every document.
- Text is written to LanceDB after the transaction that saved it, by a
  worker thread; a saved document is found once the worker has processed
  it. One process at a time writes.

## Supported versions

| Plone | Python |
|---|---|
| 6.2 | 3.13, 3.14 |
| 6.1 | 3.12 |
| 6.0 | 3.11 |

Only these combinations are supported, on Linux. The tests run on all of
them: Plone 6.2 on every push and pull request, Plone 6.1 and 6.0 when CI
is started by hand. The package depends on a pair of lancedb and pylance
versions checked together (see
[docs/compat/version-spike.md](https://github.com/collective/collective.lancedb/blob/main/docs/compat/version-spike.md)).

## Beta notes

- A new beta version may need the index to be built again. `CHANGES.md`
  says so when it does, and the status page shows `rebuild_needed` or
  `schema_mismatch`.
- Reasons, the shape of REST responses and the names of settings may change
  during the beta versions.
- Before trying it on a production site, back up the ZODB and read
  [docs/uninstall.md](https://github.com/collective/collective.lancedb/blob/main/docs/uninstall.md).

## Documentation

See [docs/index.md](https://github.com/collective/collective.lancedb/blob/main/docs/index.md).

## License

GPL-2.0-only (see `LICENSE`).
