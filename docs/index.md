# collective.lancedb documentation

| Page | What it covers |
|---|---|
| [install.md](install.md) | Installing the add-on, the first build of the index, what is replaced |
| [configuration.md](configuration.md) | Environment variables and registry settings |
| [zeo.md](zeo.md) | Roles of the processes, the single writer, the lease, readers |
| [search-behaviour.md](search-behaviour.md) | How searches differ from Plone's ZCTextIndex |
| [reasons.md](reasons.md) | Why a search answered nothing, and how to fix it |
| [rest-api.md](rest-api.md) | The `@lancedb-search` REST service |
| [operations.md](operations.md) | The status page, its warnings, maintenance actions, rebuilding and switching tables, backups, known limits |
| [uninstall.md](uninstall.md) | Going back to Plone's own full-text index |
| [vector.md](vector.md) | Vector and hybrid search: the extra `[vector]`, the model, settings, searching, the status page |
| [compat/version-spike.md](compat/version-spike.md) | Measurements: the lancedb and pylance versions |
| [compat/shared-backend.md](compat/shared-backend.md) | Measurements: one LanceDB connection per process |
| [compat/fulltext.md](compat/fulltext.md) | Measurements: what keyword search relies on |
| [compat/timing-gate.md](compat/timing-gate.md) | Measurements: search times on 50,000 documents |
| [compat/vector-cache.md](compat/vector-cache.md) | Measurements: the vector cache table |
| [compat/embedding-providers.md](compat/embedding-providers.md) | Measurements: the model on the GPU and the CPU |
| [compat/vector-index.md](compat/vector-index.md) | Measurements: the approximate index of the vectors |
