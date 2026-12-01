# Install

## Requirements

- Plone and Python: one of the combinations listed in the
  [README](../README.md). Only those run in CI, on Linux; other systems
  were not tested.
- lancedb and pylance are installed as dependencies, in a pair that was
  checked together (see [compat/version-spike.md](compat/version-spike.md)).
  Do not upgrade one of them alone.
- Vector and hybrid search need the extra `[vector]`, on Plone 6.2 only:
  see [vector.md](vector.md).
- A directory for the LanceDB tables: on a local disk of the host of the
  process that writes, or on a network file system with exactly one writer
  process (see [zeo.md](zeo.md)). Object stores are not supported.

## Install the package

This is a beta release: name the version. With pip, install it with the
constraints of your Plone version, as other add-ons:

```
pip install collective.lancedb==1.0.0b4 -c https://dist.plone.org/release/<plone version>/constraints.txt
```

In a project that installs with mxdev (as made by cookieplone), add
`collective.lancedb==1.0.0b4` to the dependencies of the backend package
and install as usual. The add-on's ZCML is loaded by `z3c.autoinclude`:
no `zcml` line is needed.

lancedb and pylance are not in Plone's constraints; pip takes the versions
this package allows.

In a container (the Plone backend image, for example), put the LanceDB
directory on a volume and name it with `COLLECTIVE_LANCEDB_URI`: a
directory inside the container is lost when the container is made again,
and the writer then stops with `store_marker_missing` (see
[zeo.md](zeo.md)). [configuration.md](configuration.md#setting-the-environment-variables)
shows how to pass the variables.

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

## Check that it works

After the first build, on the status page of the writer process:

1. `build_state` is `ready`.
2. `worker` runs and holds the lease (`lease` names this process).
3. The list of warnings is empty.
4. `outbox.pending` goes down to 0 after saving a document.
5. A search for a word of that document, on the search page, finds it.

When a search answers nothing because full-text search is unavailable
(not because no document matches), the page shows a short notice below
the content and the response carries the header
`X-Collective-Lancedb-Unavailable`: [reasons.md](reasons.md) says what
each reason means. Vector search has its own steps
([vector.md](vector.md#quick-start)).

## Upgrading

See [Upgrading the add-on](operations.md#upgrading-the-add-on).
