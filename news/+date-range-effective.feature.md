`@lancedb-search` takes a range of publication dates (`effective.query`
with one or two ISO 8601 dates, and `effective.range`), applied by the
catalog in every mode. In vector and hybrid search the range also narrows
the chunks LanceDB looks among, widened to the catalog's whole minutes and
keeping chunks without a date, so that a narrow range still finds
documents by meaning. A range of `effective` in the query of the site's
search page narrows them the same way.
