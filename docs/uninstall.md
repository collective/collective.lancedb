# Uninstall

Uninstall **collective.lancedb** in Site Setup, Add-ons. It is allowed in a
process of any role, so that the way back to Plone's own search is always
open.

Keep this order: uninstall in Site Setup, index the text again, and only
then remove the package. A package removed first leaves the catalog with
an index whose code is gone.

## What happens

- `SearchableText` becomes Plone's own `ZCTextIndex` again. **It is empty**:
  the text was kept in LanceDB, not in the ZODB.
- The indexing queue, the writer's state, the build marker, the site's
  record of its tables and of its vectors, and pending maintenance
  requests are removed from the site.
- The add-on's settings (`collective.lancedb.*`), the Site Setup entry and
  the browser layer are removed. Records of other packages are not touched.

## After the uninstall

1. Index the text again, so that searches find documents: in the ZMI,
   `portal_catalog`, tab **Indexes**, select `SearchableText` and
   **Reindex** (or reindex the whole catalog). It reads every object: on
   a large site it takes long.
2. Remove the package from the environment and restart.
3. The LanceDB directory is left on disk. Delete it when it is no longer
   needed: the directory given in `COLLECTIVE_LANCEDB_URI`, or
   `<client home>/lancedb` when the variable was not set. It holds the
   documents tables of every site of the ZODB and, where vector search
   was used, their chunks tables (`chunks__<site key>`): delete it only
   when no other site uses it.
4. Remove the `COLLECTIVE_LANCEDB_*` variables from the processes and,
   where vector search was used, `FASTEMBED_CACHE_PATH` and its model
   files when nothing else uses them.

## Not supported

Applying Plone's own catalog profile again with purging
(`purge_old=True`) replaces `SearchableText` with an empty `ZCTextIndex`
while the add-on is still installed. That is outside what the add-on
handles: uninstall and install the add-on again instead.
