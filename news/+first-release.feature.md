First alpha release. Replaces the `SearchableText` index of
`portal_catalog` with a full-text index kept in LanceDB (multilingual
keyword search), adds the REST service `@lancedb-search` with snippets, a
status page with maintenance actions, and optional vector and hybrid
search with the extra `[vector]` (Plone 6.2).
