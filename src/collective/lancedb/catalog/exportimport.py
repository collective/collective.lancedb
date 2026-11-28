"""GenericSetup's view of the full-text index.

When CMFPlone's ``catalog.xml`` is applied again without purge, the catalog
importer hands the node of SearchableText to the existing index's adapter
without comparing meta types. This adapter changes nothing, so the index
keeps its type. Exporting writes the name and the meta type only.
"""

from __future__ import annotations

from typing import Any

from Products.GenericSetup.interfaces import ISetupEnviron
from Products.GenericSetup.utils import NodeAdapterBase
from zope.component import adapter

from collective.lancedb.catalog.interfaces import ILanceTextIndex


@adapter(ILanceTextIndex, ISetupEnviron)
class LanceTextIndexNodeAdapter(NodeAdapterBase):
    def _exportNode(self) -> Any:
        return self._getObjectNode("index")

    def _importNode(self, node: Any) -> None:
        return None

    node = property(_exportNode, _importNode)
