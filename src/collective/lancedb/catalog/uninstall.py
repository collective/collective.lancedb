"""Putting back the plain SearchableText index on uninstall.

The plain index comes back empty: the text conditions match nothing until
SearchableText is reindexed (never everything). Another type, an existing
plain index or a missing index is left as it is.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.index import META_TYPE
from collective.lancedb.catalog.replace import NAME
from collective.lancedb.catalog.replace import PLAIN_META_TYPE


def restore_plain_index(site: Any) -> bool:
    """Put back an empty plain index if SearchableText is ours; remove the
    build marker. True when the index was put back."""
    catalog = site.portal_catalog
    current = catalog._catalog.indexes.get(NAME)
    restored = False
    if current is not None and getattr(current, "meta_type", "") == META_TYPE:
        catalog.delIndex(NAME)
        # The definition of CMFPlone's catalog.xml.
        extra = SimpleNamespace(
            doc_attr=NAME, index_type="Okapi BM25 Rank", lexicon_id="plone_lexicon"
        )
        catalog.addIndex(NAME, PLAIN_META_TYPE, extra)
        restored = True
    build_store.remove(site)
    return restored
