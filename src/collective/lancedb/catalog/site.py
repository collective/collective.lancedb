"""The site a catalog belongs to, found through acquisition.

Not ``getSite()``: one request may search the catalogs of two sites, a
catalog may be reached from inside a subsite, and a job may run without a
site hook. Each catalog reads its own site's table and marker.
"""

from __future__ import annotations

from typing import Any

from Acquisition import aq_chain
from Acquisition import aq_inner
from Products.CMFCore.interfaces import ISiteRoot


def portal_of(catalog: Any) -> Any | None:
    """The first ``ISiteRoot`` in the catalog's acquisition chain, or ``None``
    when the chain is broken."""
    for item in aq_chain(aq_inner(catalog)):
        if ISiteRoot.providedBy(item):
            return item
    return None
