# collective.lancedb

A Plone add-on that replaces the `SearchableText` index of `portal_catalog`
with a full-text index backed by [LanceDB](https://lancedb.com/). The text
leaves the ZODB; Plone's search entry points (the search page, live search,
collections, the REST `@search` service, add-ons calling the catalog) keep
working through the index.

**Alpha.** Read the notes below before trying it on a real site.

## What it replaces, and what it does not

- Replaced: only the `SearchableText` index, with multilingual keyword
  search (Unicode word boundaries for the body; titles and descriptions
  also match parts of words).
- Not replaced: authorization, paths, types, dates and sorting stay in
  ZCatalog. Every result is checked again by the catalog's restricted
  search.
- Text is written to LanceDB after the transaction that saved it, by a
  worker thread; one process at a time writes (see
  [docs/zeo.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/zeo.md)).
- Optional: vector and hybrid search through the REST service
  `@lancedb-search`, with the extra `[vector]` (Plone 6.2 only; see
  [docs/vector.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/vector.md)). Plone's own search entry points stay
  keyword searches.

## Supported versions

| Plone | Python |
|---|---|
| 6.2 | 3.13, 3.14 |
| 6.1 | 3.12 |
| 6.0 | 3.11 |

Only these combinations are tested in CI, on Linux. The package depends on a pair of
lancedb and pylance versions checked together (see
[docs/compat/version-spike.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/compat/version-spike.md)).

## Install

```
pip install collective.lancedb==1.0.0a1 -c https://dist.plone.org/release/<plone version>/constraints.txt
```

Then activate the add-on in Site Setup. **Right after the install, every
full-text search returns no results until the first build has finished**; the
search says why (`not_built`). See [docs/install.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/install.md).

## Alpha notes

- A new alpha version may need the table to be built again. `CHANGES.md`
  says so when it does, and the status page shows `rebuild_needed` or
  `schema_mismatch`.
- Reasons, the shape of REST responses and the names of settings may change
  during the alpha versions.
- Before trying it on a production site, back up the ZODB and read
  [docs/uninstall.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/uninstall.md).

## Documentation

See [docs/index.md](https://github.com/cmscom/collective.lancedb/blob/main/docs/index.md).

## License

GPL-2.0-only (see `LICENSE`).
