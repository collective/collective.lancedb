# Install

## Requirements

- Plone and Python: one of the combinations listed in the
  [README](../README.md). Only those run in CI.
- lancedb and pylance are installed as dependencies, in a pair that was
  checked together (see [compat/version-spike.md](compat/version-spike.md)).
  Do not upgrade one of them alone.
- Vector and hybrid search need the extra `[vector]`, on Plone 6.2 only:
  see [vector.md](vector.md).
- A directory for the LanceDB tables: on a local disk of the host of the
  process that writes, or on a network file system with exactly one writer
  process (see [zeo.md](zeo.md)). Object stores are not supported.

## Install the package

This is a pre-release: name the version. Install it with the constraints
of your Plone version, as other add-ons:

```
pip install collective.lancedb==1.0.0b2 -c https://dist.plone.org/release/<plone version>/constraints.txt
```

lancedb and pylance are not in Plone's constraints; pip takes the versions
this package allows.

Restart the Zope processes, then activate **collective.lancedb** in Site
Setup, Add-ons (or apply the profile `collective.lancedb:default`).

## What the profile does

- The `SearchableText` index of `portal_catalog` is replaced by an index of
  the type `LanceTextIndex`. Only an index of Plone's own type
  (`ZCTextIndex`) is replaced. When `SearchableText` is already of another
  type, or when collective.solr is installed, it is kept as it is and a
  warning is logged; the add-on's search service then answers with the
  reason `index_not_replaced`.
- The indexing queue (outbox), the writer's state, and the records of the
  status page are created in the site.
- The settings of [configuration.md](configuration.md) are added to the
  registry, with a Site Setup entry, **LanceDB search**.
- The permission `collective.lancedb: Manage search` is given to Manager and
  Site Administrator.

The install refuses to run in a process whose role is `none`.

## The first build

Right after the install, **every full-text search returns no results** until
the first build has finished: the search page, live search, collections,
the REST `@search` service and add-ons calling the catalog. They say why:
the reason `not_built` (see [reasons.md](reasons.md)). Nothing falls back to
listing every document.

The build is done by the indexing worker, a thread of a process with the
role `writer`. The worker starts with the first request that process
serves (not when the process starts), so open any page of the site after
the restart. It then reads every catalogued object and writes its text to
LanceDB, in batches, while the site stays usable. When it has gone through
all of them, the index becomes ready and searches answer again.

Watch the progress on the status page, `@@lancedb-status` at the site root
(see [operations.md](operations.md)): the build marker (`build_state`) goes
from `not_built` to `building` and then `ready`, and `outbox.build` shows
how many objects were processed.

## Upgrades of the profile

Every change of the profile raises its version and comes with an upgrade
step. Profile version 1001 adds the setting
`collective.lancedb.site_search_mode`: a site installed with 1.0.0b1 runs
the upgrade step (Site Setup, Add-ons) to get it; the other settings keep
their values. Until then the search page keeps the keyword ranking.

During the alpha releases, a new version may need the tables to be built
again. `CHANGES.md` says so when it does, and the status page shows
`rebuild_needed` or `schema_mismatch`.

### A development site from before the body version

A site installed with a development state of the package from before the
body version (its tables have no `body_version` column) is moved by
reinstalling the add-on and building its index again. No migration code
does it. Keep users out until the end: meanwhile searches answer nothing,
with a reason (`manifest_mismatch`, then `not_built`), and never the older
text.

1. Stop the users and every process running the older code.
2. Start one process of the new code with the role `reader` (no worker).
3. Uninstall the add-on and install it again (this makes the new queue
   with its body versions), and commit.
4. With vector search, turn it on again in the settings: uninstalling
   removed the setting.
5. Ask for **Build the index again from empty** (`build_restart`) and,
   with vector search, **Build the vectors again** (`vector_rebuild`). Both
   only record the request.
6. Once 3 to 5 are committed, start the `writer` process. Its worker
   empties the table, extracts every document again, and embeds again.
7. When keyword search, and vector search if used, are `ready` on the
   status page, let users back in.
8. The older table is listed as unused: **Delete tables no longer used**
   (`drop_unused`) removes it.

The worker must not run during 2 to 5: right after the reinstall, the
records do not yet hold writing back for the older table.

Deleting the LanceDB directory instead of step 5 also works, but is not
simpler: the writer then stops with `store_marker_missing` until **Bind a
new store** (`store_rebind_new`) is pressed in the writer process (see
[zeo.md](zeo.md)).
