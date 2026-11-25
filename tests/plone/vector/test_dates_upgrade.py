"""The upgrade from the version before the dates, through the real worker
and LanceDB: the tables of that version are brought up to date in place,
searches go on, writes wait for the columns, and Index every document
again fills the dates and the keys, once both tables have the columns."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Any

import lancedb
import pytest
import transaction
from tests.plone.catalog.test_end_to_end import World
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance.status import collect_status
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from collective.lancedb.vector import vectorize

from .test_reuse_on_site import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

DATES = ["created", "modified"]
KEY = "embedding_key"


class Older(Site):
    """A site whose tables and record are those of the version before the
    key and the dates (rows without them, the earlier extraction)."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
        super().__init__(world, monkeypatch)
        portal = world.portal
        transaction.begin()
        self.documents = active_table(portal)
        self.chunk_table = chunks_table_name(site_id_of(portal))
        raw = lancedb.connect(str(world.uri))
        raw.open_table(self.documents).drop_columns(DATES)
        raw.open_table(self.chunk_table).drop_columns([KEY, *DATES])
        versions = manifest._annotations(portal)[manifest.MANIFEST_KEY]["versions"]
        manifest._annotations(portal)[manifest.MANIFEST_KEY]["versions"] = dict(
            versions, columns=manifest.PREVIOUS_COLUMNS_HASH, extractor="extract-2"
        )
        transaction.commit()
        self.restart()

    def restart(self) -> None:
        """What this process knew of the tables goes, as with a restart."""
        backend = self.world.backend
        vectorize._key_columns.pop(backend, None)
        vectorize._said_complete.pop(backend, None)
        for table in (self.documents, self.chunk_table):
            backend.refresh(table)

    def rows(self, table: str) -> list[dict[str, Any]]:
        transaction.begin()
        uid = self.world.portal["page"].UID()
        found = (
            lancedb.connect(str(self.world.uri))
            .open_table(table)
            .search()
            .where(f"uid = '{uid}'")
            .limit(None)
            .to_list()
        )
        return [row for row in found if not row.get("is_deleted")]

    def shapes(self) -> tuple[str, str]:
        backend = self.world.backend
        return (
            backend.document_table_shape(self.documents),
            backend.chunk_table_shape(self.chunk_table, 384),
        )

    def warnings(self) -> list[str]:
        transaction.begin()
        return list(collect_status(self.world.portal).warnings)

    def reindex(self) -> None:
        transaction.begin()
        actions.run(self.world.portal, "reindex_all", now=time.time())
        transaction.commit()
        self.world.drain(limit=80)
        self.until_ready()


@pytest.fixture
def older(
    world: World,  # noqa: F811
    functional: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Older]:
    yield Older(world, monkeypatch)


def test_searches_go_on_and_writes_wait_for_the_columns(older: Older) -> None:
    world = older.world  # noqa: F811
    assert older.shapes() == ("older", "older")
    # The table of the earlier version is searched as it is.
    assert world.search("Harbor") == ["page"]
    transaction.begin()
    assert manifest.writes_held(world.portal) == "columns"
    # One round: the dates are added and recorded, the columns only.
    world.worker.tick()
    transaction.begin()
    assert older.shapes()[0] == "current"
    versions = manifest.read(world.portal).versions
    assert versions is not None
    assert versions.columns == manifest.columns_hash()
    assert versions.extractor == "extract-2"
    assert manifest.writes_held(world.portal) is None
    assert "rebuild_needed" in older.warnings()
    # Writes go on.
    world.document("other", "Lighthouse visiting times")
    world.drain()
    assert world.search("Lighthouse") == ["other"]


def test_one_reindex_fills_the_dates_and_the_keys(
    older: Older, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        older.world.worker.tick()
        older.until_ready()
    assert older.shapes() == ("current", "current")
    assert "the chunks table has the key and date columns" in caplog.text
    # Not yet: the rows are those of the earlier version, and adding the
    # columns did not write them again.
    assert all(row["created"] is None for row in older.rows(older.documents))
    assert all(
        row["created"] is None and row[KEY] is None
        for row in older.rows(older.chunk_table)
    )
    older.reindex()
    (document,) = older.rows(older.documents)
    assert document["created"] is not None and document["modified"] is not None
    chunks = older.rows(older.chunk_table)
    assert chunks and all(
        row[KEY] and row["created"] == document["created"] for row in chunks
    )
    assert "rebuild_needed" not in older.warnings()


def test_a_reindex_while_the_chunks_lack_the_columns_is_needed_again(
    older: Older, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backend = older.world.backend
    original = backend.add_chunk_columns
    refusing = [True]

    def refuse(*args: Any, **kw: Any) -> Any:
        if refusing[0]:
            raise BackendError("the commit failed")
        return original(*args, **kw)

    monkeypatch.setattr(backend, "add_chunk_columns", refuse)
    with caplog.at_level(logging.INFO):
        older.world.worker.tick()
        older.until_ready()
        older.reindex()
    assert older.shapes() == ("current", "older")
    assert "could not be added" in caplog.text
    assert "the chunks table has the key and date columns" not in caplog.text
    # The documents have their dates; the chunks were written without.
    (document,) = older.rows(older.documents)
    assert document["created"] is not None
    assert all(KEY not in row for row in older.rows(older.chunk_table))
    # Started again, the writer adds the columns; the rows stay as they are.
    refusing[0] = False
    older.restart()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        older.save()
        older.until_ready()
    assert older.shapes() == ("current", "current")
    assert "the chunks table has the key and date columns" in caplog.text
    older.reindex()
    chunks = older.rows(older.chunk_table)
    assert chunks and all(row[KEY] and row["created"] is not None for row in chunks)
