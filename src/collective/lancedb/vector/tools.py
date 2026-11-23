"""Read-only helpers for an operator's shell (``zconsole debug``).

They read the ZODB only: no role, no lease and no LanceDB directory is
needed, and nothing is written.
"""

from __future__ import annotations

from typing import Any

from collective.lancedb.vector.state import state_of


def truncated_documents(app: Any, site_path: str) -> list[dict[str, Any]] | None:
    """The documents whose chunks were cut at the chunk limit, as the
    status page counts them (``vector.truncated_docs``).

    Each is ``{"uid", "path", "title"}``, with the path (from the catalog's UID
    index) and the title of the document, ``None`` when it is not found; never
    the text. ``None`` when the site's record does not keep them yet (made
    before this version, until **Build the vectors again**), and an empty
    list for a site without vector search.
    """
    site = app.unrestrictedTraverse(site_path)
    state = state_of(site)
    if state is None:
        return []
    if state.truncated_docs is None:
        return None
    from zope.component.hooks import site as site_hook

    from collective.lancedb.indexing.plone import resolve_object

    found = []
    # The catalog of this site answers the uids.
    with site_hook(site):
        for uid in state.truncated_uids():
            obj = resolve_object(site, uid)
            found.append(
                {
                    "uid": uid,
                    "path": None if obj is None else "/".join(obj.getPhysicalPath()),
                    "title": None if obj is None else obj.Title(),
                }
            )
    return found
