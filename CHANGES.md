# Changelog

<!--
   You should *NOT* be adding new change log entries to this file.
   Add a file in the news/ directory instead (towncrier).
-->

<!-- towncrier release notes start -->

## 1.0.0b4 (2026-12-01)


### Internal:

- CI runs Plone 6.1 and 6.0 on every push and pull request too, not only when
  it is started by hand, so every change is checked on all four supported
  combinations. The release workflow calls CI without the input it no longer
  needs.
- Pushing a version tag publishes the release from GitHub Actions
  (`.github/workflows/release.yml`): the tag is checked, CI runs on all four
  combinations, the files are built once, smoke-tested, published to PyPI
  with Trusted Publishing and attached to a signed GitHub release.
- The release checklist gives commands that work with the current
  `scripts/check_forbidden.py` for the unpacked sdist and wheel, and a test
  follows them.


### Documentation:

- The measurement pages and the probes no longer refer to notes that are not
  published.
- The measurement pages point to the raw output behind their numbers, or say
  where only the result table, as it was written down at the time, remains.
  Two new pages record the memory and fragments of a writer and the time from
  an edit to the search, which the operations and search pages quote. The
  model tests check the chunk size in tokens that the vector page gives.
- The version spike page gives the number of old versions the cleanup check
  removed as its raw result records it (16, not 9), and no longer announces
  runs that were not made.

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
