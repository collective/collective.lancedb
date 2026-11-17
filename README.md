# collective.lancedb

Work in progress. Not ready for use.

collective.lancedb is a Plone add-on that replaces the `SearchableText` index of `portal_catalog` with LanceDB. It improves full-text search, keeps the text index out of the ZODB, and adds optional vector and hybrid search. Authorization, paths, types and sorting stay in ZCatalog.

## Supported versions

| Plone | Python |
|---|---|
| 6.2 | 3.13, 3.14 |
| 6.1 | 3.12 |
| 6.0 | 3.11 |

Only these combinations are tested in CI. The package depends on
lancedb 0.41 and pylance 14.0 (see `docs/compat/version-spike.md`).

## License

GPLv2
