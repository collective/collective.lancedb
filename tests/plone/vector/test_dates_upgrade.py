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
import pyarrow as pa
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
    # Started again, the writer adds the columns, with nothing saved: the
    # rows written without them stay without dates and keys.
    refusing[0] = False
    older.restart()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        older.world.worker.tick()
        older.until_ready()
    assert older.shapes() == ("current", "current")
    assert "the chunks table has the key and date columns" in caplog.text
    chunks = older.rows(older.chunk_table)
    assert chunks and all(row[KEY] is None and row["created"] is None for row in chunks)
    # Only Index every document again fills them.
    older.reindex()
    chunks = older.rows(older.chunk_table)
    assert chunks and all(row[KEY] and row["created"] is not None for row in chunks)


def test_an_edit_waits_while_the_dates_cannot_be_added(
    older: Older, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = older.world  # noqa: F811
    backend = world.backend
    original = backend.add_document_columns
    refusing = [True]

    def refuse(*args: Any, **kw: Any) -> Any:
        if refusing[0]:
            raise BackendError("the commit failed")
        return original(*args, **kw)

    monkeypatch.setattr(backend, "add_document_columns", refuse)
    with caplog.at_level(logging.WARNING):
        world.document("other", "Lighthouse visiting times")
        world.drain()
    assert "could not be added to the documents table" in caplog.text
    assert older.shapes()[0] == "older"
    transaction.begin()
    assert manifest.writes_held(world.portal) == "columns"
    # The edit is kept, not written; searches go on meanwhile.
    assert world.search("Lighthouse") == []
    assert world.search("Harbor") == ["page"]
    refusing[0] = False
    world.drain()
    assert older.shapes()[0] == "current"
    assert world.search("Lighthouse") == ["other"]


def test_a_record_lost_after_the_columns_were_added_is_written_again(
    older: Older, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ZODB.POSException import ConflictError

    world = older.world  # noqa: F811
    original = manifest.record_columns_migrated
    conflicting = [True]

    def record_then_conflict(site: Any) -> bool:
        found = original(site)
        if conflicting[0]:
            # The worker aborts its transaction: the record goes with it.
            raise ConflictError()
        return found

    monkeypatch.setattr(manifest, "record_columns_migrated", record_then_conflict)
    world.worker.tick()
    assert older.shapes()[0] == "current"
    transaction.begin()
    versions = manifest.read(world.portal).versions
    assert versions is not None
    assert versions.columns == manifest.PREVIOUS_COLUMNS_HASH
    assert manifest.writes_held(world.portal) == "columns"
    conflicting[0] = False
    world.worker.tick()
    transaction.begin()
    versions = manifest.read(world.portal).versions
    assert versions is not None
    assert versions.columns == manifest.columns_hash()
    assert manifest.writes_held(world.portal) is None
    world.document("other", "Lighthouse visiting times")
    world.drain()
    assert world.search("Lighthouse") == ["other"]


# -- a reader in another interpreter ------------------------------------------------

# Another interpreter reads, as a reading Plone process does: its own
# LanceDB handles, and the site's record as stored. ``previous`` makes its
# code the version before the dates, which computes the previous hash.
_READER = """
import json
import sys
from dataclasses import replace
from pathlib import Path

from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.catalog import gate
from collective.lancedb.maintenance import manifest

uri, table, site_id, stored, code = sys.argv[1:6]
record = manifest._decode(json.loads(stored))
manifest.read = lambda site: record
if code == "previous":
    current = manifest.current_versions()
    previous = replace(current, columns=manifest.PREVIOUS_COLUMNS_HASH)
    manifest.current_versions = lambda: previous
backend = ReadOnlyBackend(Path(uri))
records = backend.read_records(table, site_id, limit=10)
print(json.dumps({
    "refused": gate.columns_differ(None),
    "shape": backend.document_table_shape(table),
    "created": sorted({r.created is not None for r in records}),
}))
"""


def read_elsewhere(older: Older, code: str = "this") -> dict[str, Any]:
    import json
    import subprocess
    import sys

    transaction.begin()
    portal = older.world.portal
    stored = dict(manifest._annotations(portal)[manifest.MANIFEST_KEY])
    for key in ("versions", "previous_versions"):
        if stored.get(key) is not None:
            stored[key] = dict(stored[key])
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _READER,
            str(older.world.uri),
            older.documents,
            site_id_of(portal),
            json.dumps(stored),
            code,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    found: dict[str, Any] = json.loads(done.stdout.splitlines()[-1])
    return found


def test_a_reader_elsewhere_reads_the_older_table_then_the_new_one(
    older: Older,
) -> None:
    before = {"refused": False, "shape": "older", "created": [False]}
    assert read_elsewhere(older) == before
    # A reader of the version before the dates reads its own table.
    assert read_elsewhere(older, "previous") == before
    older.world.worker.tick()
    older.until_ready()
    assert read_elsewhere(older) == {
        "refused": False,
        "shape": "current",
        "created": [False],
    }
    # That reader refuses the record of this version.
    assert read_elsewhere(older, "previous")["refused"] is True
    older.reindex()
    assert read_elsewhere(older)["created"] == [True]


def test_a_chunks_table_of_another_shape_does_not_hold_the_documents_back(
    older: Older,
) -> None:
    from collective.lancedb.backend.schema import TIMESTAMP
    from collective.lancedb.vector.vectorize import state_of

    world = older.world  # noqa: F811
    # The chunks table with one date only: a shape no version makes.
    lancedb.connect(str(world.uri)).open_table(older.chunk_table).add_columns(
        pa.schema([pa.field("created", TIMESTAMP)])
    )
    older.restart()
    assert older.shapes() == ("older", "other")
    before = older.rows(older.chunk_table)
    older.save(lambda doc: doc.setTitle("Harbor opening hours, winter"))
    # One round: the documents get their dates, in the round's transaction,
    # which the refused chunks table does not take back.
    world.worker.tick()
    transaction.begin()
    versions = manifest.read(world.portal).versions
    assert versions is not None
    assert versions.columns == manifest.columns_hash()
    assert manifest.writes_held(world.portal) is None
    assert older.shapes() == ("current", "other")
    # The documents are written from then on; the chunks wait.
    world.drain()
    assert world.search("winter") == ["page"]
    transaction.begin()
    found = state_of(world.portal)
    assert found is not None
    assert world.portal["page"].UID() in found.pending
    assert older.rows(older.chunk_table) == before
