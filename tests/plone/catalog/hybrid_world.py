"""A world for the tests of the search page's hybrid ranking: documents
in a real catalog, written to the fake backend behind the search entrance
and embedded with the fake model."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from tests.plone.vector.conftest import Site as VectorSite

from collective.lancedb.vector.state import state_of
from plone import api

from .conftest import Lance

BODIES = {
    "kw": "apples",
    "near": "search search",
    "mid": "search results",
    "far": "search pears plums",
}


class World:
    """Documents written to the fake backend, embedded with the fake model,
    and found by the words in the order of ``match``."""

    def __init__(self, lance: Lance, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lance = lance
        self.portal = lance.portal
        self.catalog = lance.catalog
        api.portal.get_tool("portal_workflow").setDefaultChain(
            "simple_publication_workflow"
        )
        self.vector = VectorSite(self.portal, monkeypatch)
        # One backend: the one behind the search entrance.
        self.vector.backend = lance.entrance.backend
        self.vector.setting("vector_enabled", True)
        self.vector.setting("site_search_mode", "hybrid")
        self.uids: dict[str, str] = {}

    def add(
        self, bodies: Mapping[str, str], *, publish: bool = True, **kw: Any
    ) -> None:
        from Products.CMFCore.indexing import processQueue

        for name in bodies:
            doc = api.content.create(
                self.portal, kw.get("type", "Document"), id=name, title=name
            )
            if publish:
                api.content.transition(doc, "publish")
            if "effective" in kw:
                doc.setEffectiveDate(kw["effective"])
                doc.reindexObject()
            self.uids[name] = doc.UID()
        processQueue()
        self.vector.write(
            *(
                self.vector.doc(self.uids[name], 1, body)
                for name, body in bodies.items()
            )
        )

    def embed(self) -> None:
        for _ in range(50):
            self.vector.tick()
            state = state_of(self.portal)
            if state is not None and state.state == "ready":
                break
        assert state is not None and state.state == "ready"

    def match(self, *names: str) -> None:
        self.lance.match(*(self.uids[name] for name in names))

    def search(self, text: str = "search", **query: Any) -> list[str]:
        marked = {"query": text, "lancedb_mode": "hybrid"}
        return [
            b.getId for b in self.catalog.searchResults(SearchableText=marked, **query)
        ]

    def scored(self, text: Any, **query: Any) -> list[tuple[str, int]]:
        return [
            (b.getId, b.data_record_score_)
            for b in self.catalog.searchResults(SearchableText=text, **query)
        ]

    def ordered(self, text: Any, **query: Any) -> list[str]:
        """The ids in the catalog's order. The scores themselves are not
        compared: ZCatalog adds one for every set it intersects them with,
        and its query plan decides how many come after the text index."""
        return [
            b.getId for b in self.catalog.searchResults(SearchableText=text, **query)
        ]


MARKED = {"query": "search", "lancedb_mode": "hybrid"}
