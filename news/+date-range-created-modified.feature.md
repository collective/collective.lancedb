Ranges of `created` and `modified` now narrow the candidates of vector and
hybrid search too, as ranges of `effective` do: the REST service takes
`created.query`, `created.range`, `modified.query` and `modified.range`,
and the range of `created` that the search page asks for reaches LanceDB.
Both tables keep the two dates. The writer adds the columns in place to
tables of the previous version; the extraction version goes up, and
**Index every document again** writes every row with its dates once both
tables have the columns (see the upgrade notes in `docs/operations.md`).
