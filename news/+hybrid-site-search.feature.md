The site's search page can be ranked by hybrid search: set
`collective.lancedb.site_search_mode` to `hybrid` (LanceDB search
settings). With vector search available, the page fuses the keyword and
the vector rankings, after the page's permissions, dates and conditions
were applied to the candidates; otherwise it keeps the keyword ranking.
Live search, collections, `@search` and `@querystring-search` are
unchanged. The upgrade
step to profile version 1001 adds the setting to existing sites.
`collective.lancedb.search.explain.explain_site_search` (Python only)
tells the keyword and vector ranks, the scores and the distance behind
each result of the page, for the results the user was given.
