# Install

## Requirements

- Plone and Python: one of the combinations listed in the
  [README](../README.md). Only those run in CI.
- lancedb and pylance are installed as dependencies, in a pair that was
  checked together (see [compat/version-spike.md](compat/version-spike.md)).
  Do not upgrade one of them alone.
- Vector and hybrid search need the extra `[vector]`, on Plone 6.2 only:
  see [vector.md](vector.md).
- A local directory for the LanceDB tables, on the host of the process that
  writes (see [zeo.md](zeo.md)). Network file systems and object stores are
  not supported.

## Install the package

This is a pre-release: name the version.

```
pip install collective.lancedb==1.0.0a1
```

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

Before the first public release (1.0.0a1), the profile has no upgrade
steps: a development site installed with an earlier state of the package
is reinstalled or has its profile applied again. After the first release,
every change of the profile raises its version and comes with an upgrade
step.

During the alpha releases, a new version may need the tables to be built
again. `CHANGES.md` says so when it does, and the status page shows
`rebuild_needed` or `schema_mismatch`.
