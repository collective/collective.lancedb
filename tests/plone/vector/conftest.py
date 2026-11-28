"""A portal with a fake backend and a fake model behind the real settings,
annotations and writer state."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from tests.versions import TEST_VERSION
from tests.versions import stamped

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from collective.lancedb.vector import service
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import remove_record

pytestmark = pytest.mark.plone

NOW = datetime(2026, 4, 11, tzinfo=UTC)
PUBLIC = FilterColumns(("Anonymous",), None, None)
PREFIX = "collective.lancedb"


def gen(number: int) -> str:
    return f"{number:016x}"


class Keep:
    def may_continue(self) -> bool:
        return True


@contextmanager
def keepalive() -> Any:
    yield Keep()


class Site:
    """A portal with a fake backend and a fake model behind the real
    settings, annotations and writer state."""

    def __init__(
        self, portal: Any, monkeypatch: pytest.MonkeyPatch, *, record: bool = True
    ) -> None:
        self.portal = portal
        self.monkeypatch = monkeypatch
        if record:
            # What the add-on's install does.
            ensure_record(portal)
        else:
            remove_record(portal)
        self.site_id = site_id_of(portal)
        self.documents = active_table(portal)
        self.chunks = chunks_table_name(self.site_id)
        self.backend = FakeBackend()
        self.backend.ensure_table(self.documents)
        self.model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
        )
        self.asked: list[tuple[str, bool]] = []
        self.installed = True
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: self.installed)
        monkeypatch.setattr(vectorize, "shared_provider", self._provider)
        # The search path has its own provider: it never downloads.
        self.search_model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
        )
        monkeypatch.setattr(service, "shared_provider", self._search_provider)
        monkeypatch.setenv(THREADS_ENV, "2")
        self.lease = True
        self.now = 1000.0

    def _provider(self, model_id: str, *, allow_download: bool) -> Any:
        self.asked.append((model_id, allow_download))
        return self.model

    def _search_provider(self, model_id: str, *, allow_download: bool) -> Any:
        self.asked.append((model_id, allow_download))
        return self.search_model

    def setting(self, name: str, value: Any) -> None:
        self.portal.portal_registry[f"{PREFIX}.{name}"] = value

    def write(self, *items: Any) -> None:
        batch = WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
            indexed_at=NOW,
        )
        result = self.backend.apply(self.documents, batch)
        vectorize.after_apply(self.portal, self.backend, batch, result)

    def doc(self, uid: str, generation: int = 1, body: str = "some words") -> Any:
        # The version the site holds for the uid, as the worker writes.
        return stamped(
            self.portal,
            DocumentRecord(
                self.site_id,
                uid,
                gen(generation),
                "t",
                None,
                body,
                PUBLIC,
                body_version=TEST_VERSION,
                body_contract=BODY_CONTRACT,
            ),
        )

    def tick(self) -> Any:
        self.now += 1.0
        return vectorize.tick(
            self.portal,
            self.backend,
            now=self.now,
            clock=lambda: 0.0,
            lease_ok=lambda: self.lease,
            keepalive=keepalive,
        )


@pytest.fixture
def site(integration: Any, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(integration["portal"], monkeypatch)
