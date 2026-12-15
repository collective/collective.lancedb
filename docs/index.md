# collective.lancedb documentation

To install and run the add-on, [install.md](install.md),
[configuration.md](configuration.md) and [zeo.md](zeo.md) are enough; the
other pages are for when you need them.

## Getting started

| Page | What it covers |
|---|---|
| [install.md](install.md) | Installing the add-on, the first build of the index, checking that it works |
| [zeo.md](zeo.md) | Examples of settings per process, the roles, the single writer, the lease, readers |

## Configuration and use

| Page | What it covers |
|---|---|
| [configuration.md](configuration.md) | Environment variables and registry settings, and where to set them |
| [search-behaviour.md](search-behaviour.md) | How searches differ from Plone's ZCTextIndex |
| [vector.md](vector.md) | Vector and hybrid search: a quick start, the extra `[vector]`, the model, settings, searching, the vector cache |
| [rest-api.md](rest-api.md) | The `@lancedb-search` REST service |
| [reasons.md](reasons.md) | Why a search answered nothing, and how to fix it |

## Maintenance

| Page | What it covers |
|---|---|
| [operations.md](operations.md) | The status page, its warnings, upgrading, maintenance actions, rebuilding and switching tables, backups, known limits |
| [uninstall.md](uninstall.md) | Going back to Plone's own full-text index |

## Measurements

Records of the measurements behind the docs. They are not needed to run
the add-on.

| Page | What it covers |
|---|---|
| [compat/version-spike.md](compat/version-spike.md) | The lancedb and pylance versions |
| [compat/shared-backend.md](compat/shared-backend.md) | One LanceDB connection per process |
| [compat/fulltext.md](compat/fulltext.md) | What keyword search relies on |
| [compat/timing-gate.md](compat/timing-gate.md) | Search times on 50,000 documents |
| [compat/vector-cache.md](compat/vector-cache.md) | The vector cache table |
| [compat/embedding-providers.md](compat/embedding-providers.md) | The model on the GPU and the CPU |
| [compat/vector-index.md](compat/vector-index.md) | The approximate index of the vectors |
| [compat/writer-memory.md](compat/writer-memory.md) | Memory and fragments of a writer |
| [compat/search-cache.md](compat/search-cache.md) | Search times and the capacities of the caches |
| [compat/writer-cache.md](compat/writer-cache.md) | Memory of a writer with 64 MiB or 256 MiB for index details |
| [compat/edit-to-search.md](compat/edit-to-search.md) | From an edit to the search |
