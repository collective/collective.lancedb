"""plone.restapi's query parser for the full-text index.

``@search`` looks up a parser per index; one is registered for ZCTextIndex
only, so without this a query with SearchableText fails.
"""

from __future__ import annotations

from plone.restapi.interfaces import IIndexQueryParser
from plone.restapi.search.query import ZCTextIndexQueryParser
from zope.component import adapter
from zope.interface import Interface
from zope.interface import implementer

from collective.lancedb.catalog.interfaces import ILanceTextIndex


@implementer(IIndexQueryParser)
@adapter(ILanceTextIndex, Interface, Interface)
class LanceTextIndexQueryParser(ZCTextIndexQueryParser):
    """Reads the query as for ZCTextIndex: a string."""
