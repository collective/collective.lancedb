"""The site's search page (@@search), ranked by hybrid search when the
site's setting says so.

Plone's view and template are kept; only the catalog query it makes is
looked at, after Plone has prepared it (the text munged, the sort order
taken from the site's default). The query asks the full-text index for
the hybrid ranking with an option of its ``SearchableText`` value; the
index decides whether it can give it. Live search (@@ajax-search) is
Plone's own view and is not changed.
"""

from __future__ import annotations

import os
from typing import Any

from Acquisition import aq_base
from Products.CMFCore.utils import getToolByName
from Products.CMFPlone.browser import search as plone_search
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile

from collective.lancedb.catalog.index import HYBRID
from collective.lancedb.catalog.interfaces import ILanceTextIndex
from collective.lancedb.catalog.site import portal_of
from collective.lancedb.vector.vectorize import site_search_mode

TEXT_INDEX = "SearchableText"
MODE_OPTION = "lancedb_mode"

_TEMPLATE = os.path.join(
    os.path.dirname(plone_search.__file__), "templates", "search.pt"
)


def hybrid_query(context: Any, query: dict[str, Any]) -> dict[str, Any]:
    """``query`` with the full-text search asked for the hybrid ranking,
    when that ranking applies; otherwise ``query`` as it is.

    It applies with the site's setting, a text to search for, results
    sorted by relevance (no ``sort_on``), no uids named, and the add-on's
    index in place.
    """
    text = query.get(TEXT_INDEX)
    if not isinstance(text, str) or not text.strip():
        return query
    if query.get("sort_on") or "UID" in query:
        return query
    catalog = getToolByName(context, "portal_catalog")
    site = portal_of(catalog)
    if site is None or site_search_mode(site) != HYBRID:
        return query
    index = catalog._catalog.indexes.get(TEXT_INDEX)
    if index is None or not ILanceTextIndex.providedBy(aq_base(index)):
        return query
    marked = dict(query)
    marked[TEXT_INDEX] = {"query": text, MODE_OPTION: HYBRID}
    return marked


class SiteSearch(plone_search.Search):
    index = ViewPageTemplateFile(_TEMPLATE)

    def __call__(self) -> Any:
        return self.index()

    def filter_query(self, query: Any) -> Any:
        found = super().filter_query(query)
        # None: nothing to search for, and Plone answers with no results.
        return found if found is None else hybrid_query(self.context, found)
