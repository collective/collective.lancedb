"""On a real site, with the real worker and LanceDB: saving a document whose
text did not change embeds nothing, and the ACL rule that removes the
chunks of a document waiting for its vectors still holds."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import transaction
from tests.plone.catalog.test_end_to_end import World
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.vector import service
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import state_of
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

#: Words enough for several chunks with the model below.
DESCRIPTION = " ".join(f"word{number}" for number in range(120))


class Site:
    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        self.world = world
        self.model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=32, prefix_tokens=5
        )
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
        monkeypatch.setattr(
            vectorize, "shared_provider", lambda model_id, **kw: self.model
        )
        monkeypatch.setattr(
            service, "shared_provider", lambda model_id, **kw: self.model
        )
        monkeypatch.setenv(THREADS_ENV, "2")
        self.doc = world.document("page", "Harbor opening hours")
        self.doc.setDescription(DESCRIPTION)
        self.doc.reindexObject()
        transaction.commit()
        world.tick_until("ready")
        world.drain(limit=60)
        portal = world.portal
        ensure_record(portal)
        portal.portal_registry["collective.lancedb.vector_enabled"] = True
        transaction.commit()
        self.until_ready()
        self.model.calls.clear()

    def until_ready(self, limit: int = 80) -> None:
        for _ in range(limit):
            self.world.worker.tick()
            transaction.begin()
            found = state_of(self.world.portal)
            if found is not None and found.state == "ready" and not found.pending:
                return
        raise AssertionError("vector search did not become ready")

    def embedded(self) -> int:
        return sum(len(texts) for kind, texts in self.model.calls if kind == "passages")

    def save(self, change: Any = None) -> None:
        """Save the document as the edit form does: every index again."""
        transaction.begin()
        doc = self.world.portal["page"]
        if change is not None:
            change(doc)
        doc.reindexObject()
        transaction.commit()

    def transition(self, name: str) -> None:
        transaction.begin()
        api.content.transition(self.world.portal["page"], name)
        transaction.commit()

    def page_chunks(self) -> int:
        """The chunk rows of the document (the site root has its own)."""
        transaction.begin()
        uid = self.world.portal["page"].UID()
        page = self.world.backend.chunk_keys(self._chunks_table(), [uid], limit=1000)
        return len(page.rows)

    def _chunks_table(self) -> Any:
        from collective.lancedb.backend.schema import chunks_table_name
        from collective.lancedb.site import site_id_of

        return chunks_table_name(site_id_of(self.world.portal))


@pytest.fixture
def site(
    world: World,  # noqa: F811
    functional: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    yield Site(world, monkeypatch)


def test_saving_without_a_change_embeds_nothing(site: Site) -> None:
    site.save()
    site.until_ready()
    assert site.embedded() == 0


def test_changing_only_the_date_embeds_nothing(site: Site) -> None:
    from DateTime import DateTime

    site.save(lambda doc: doc.setEffectiveDate(DateTime("2026/01/01 GMT+0")))
    site.until_ready()
    assert site.embedded() == 0


def test_a_new_word_embeds_its_chunk_only(site: Site) -> None:
    total = site.page_chunks()
    assert total > 2
    site.save(lambda doc: doc.setDescription(DESCRIPTION.replace("word119", "other")))
    site.until_ready()
    assert 0 < site.embedded() < total


def test_an_acl_change_written_while_the_vectors_wait_embeds_again(site: Site) -> None:
    total = site.page_chunks()
    # The model is not there for a while: the worker writes the edit, then
    # the ACL change, before the vectors are made.
    site.model.engine_state = "not_loaded"
    site.save()
    site.world.worker.tick()
    site.transition("retract")
    site.world.worker.tick()
    site.model.engine_state = "loaded"
    site.until_ready()
    # The chunks of the older body went with the ACL change.
    assert site.embedded() == total


def test_an_acl_change_folded_into_the_edit_uses_the_vectors_again(site: Site) -> None:
    # Saved and retracted before the worker takes the document: one upsert.
    site.save()
    site.transition("retract")
    site.until_ready()
    assert site.embedded() == 0
