# Changelog

<!--
   You should *NOT* be adding new change log entries to this file.
   Add a file in the news/ directory instead (towncrier).
-->

<!-- towncrier release notes start -->

## 1.0.0b3 (2026-11-30)


### New features:

- First public release. Replaces the `SearchableText` index of
  `portal_catalog` with a full-text index kept in LanceDB, with keyword
  search in many languages (Unicode word boundaries; titles and descriptions
  also match parts of words), while the catalog keeps authorization, paths,
  types, dates and sorting and checks every result again. Text is written by
  a worker after the transaction, by one writer process, on a local disk or
  a network file system. Adds the REST service `@lancedb-search` with
  snippets and ranges of dates, a status page with maintenance actions, and,
  with the extra `[vector]` on Plone 6.2, vector and hybrid search: through
  `@lancedb-search`, and on the site's search page when
  `collective.lancedb.site_search_mode` is `hybrid`. Vectors of unchanged
  text are kept, and a vector cache made elsewhere can be brought to a site
  from a source you trust.
