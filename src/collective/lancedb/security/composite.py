"""Whether a CompositeIndex hides the ACL key from the full-text index.

A CompositeIndex (an index that provides ``ITransposeQuery``) with
``allowedRolesAndUsers`` among its components removes that key from the
query before any index runs. The full-text index then sees no key and does
not prefilter. Results are still restricted by the catalog, so nothing
leaks, but LanceDB returns more candidates; the status page warns about it.
"""

from __future__ import annotations

from typing import Any

from Products.PluginIndexes.interfaces import ITransposeQuery

ACL_INDEX = "allowedRolesAndUsers"


def composite_hides_acl(catalog: Any) -> bool:
    for index in catalog.getIndexObjects():
        if not ITransposeQuery.providedBy(index):
            continue
        names = getattr(index, "getIndexNames", None) or getattr(
            index, "getIndexSourceNames", None
        )
        if names is not None and ACL_INDEX in names():
            return True
    return False
