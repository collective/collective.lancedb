Hybrid search has a post-ranking hook: an add-on may register an
`IHybridReranker` (`collective.lancedb.interfaces`) to reorder the fused
ranking of `@lancedb-search` with `mode=hybrid` and of the search page set
to hybrid, for example with a reranking model. It is given every fused
result the user may find, before the ranking is cut to a page's depth; the
results it leaves out follow in the fused order. Each result comes with
its fused rank and fused score, and its rank on each side. A failure or an
answer that is not a reordering leaves the fused order, is logged, and is
counted on the status page (`vector.rerank_applied`,
`vector.rerank_ignored`). The interface may still change before 1.0.
`collective.lancedb.search.explain.explain_site_search` is now a public
Python API (beta, its form may change before 1.0), documented with the
fields of its result, for a screen for managers or a script: it tells
what became of the hook and each result's fused rank, and `rerank=False`
leaves the hook out.
