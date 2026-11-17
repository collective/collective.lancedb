"""Binding a new store restarts every site's build in the caller's
transaction (spec 02, 7.1)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction

from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import bind_new_store
from collective.lancedb.store import StoreBindRefused
from collective.lancedb.store import read_binding
from collective.lancedb.store import read_marker
from collective.lancedb.store import write_marker

pytestmark = pytest.mark.plone


class HoldingWorker:
    writer_id = "this-process"


@pytest.fixture
def ready(
    functional: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    from collective.lancedb.indexing import runner

    portal = functional["portal"]
    build_store.save(portal, Marker(READY, table_created=True))
    transaction.commit()
    directory = tmp_path / "lancedb"
    write_marker(directory, "id-old")
    db = functional["zodbDB"]
    # This process's worker holds the lease (taken before the request).
    monkeypatch.setattr(runner, "current_worker", HoldingWorker)
    lease.acquire(db, HoldingWorker.writer_id, now=time.time(), ttl=600)
    transaction.begin()
    yield {
        "portal": portal,
        "db": functional["zodbDB"],
        "settings": Settings(role=Role.WRITER, uri=directory, client_home=tmp_path),
        "directory": directory,
    }
    transaction.abort()
    lease.release(db, HoldingWorker.writer_id)


def test_new_restarts_builds(ready: dict[str, Any]) -> None:
    portal = ready["portal"]
    binding = bind_new_store(portal, ready["db"], ready["settings"])
    transaction.commit()
    assert binding.store_id == read_marker(ready["directory"]) != "id-old"
    marker = build_store.load(portal)
    assert isinstance(marker, Marker) and marker.state == NOT_BUILT
    progress = get_outbox(portal).build_progress()
    assert progress is not None and progress.restart and progress.done == 0
    held = lease.read(ready["db"])
    assert held is not None and held.owner == HoldingWorker.writer_id  # untouched


def test_bind_new_store_and_reset_are_one_transaction(ready: dict[str, Any]) -> None:
    portal = ready["portal"]
    before = read_binding(portal._p_jar.root())
    bind_new_store(portal, ready["db"], ready["settings"])
    transaction.abort()
    # The record, the marker and the build record go back together; only the
    # marker file was rewritten (ID_MISMATCH until called again).
    assert read_binding(portal._p_jar.root()) == before
    marker = build_store.load(portal)
    assert isinstance(marker, Marker) and marker.state == READY
    assert get_outbox(portal).build_progress() is None


@pytest.mark.parametrize("worker", ["another-process", None])
def test_bind_new_store_refuses_when_another_process_holds_the_lease(
    ready: dict[str, Any], monkeypatch: pytest.MonkeyPatch, worker: str | None
) -> None:
    from collective.lancedb.indexing import runner

    portal = ready["portal"]
    transaction.abort()
    lease.release(ready["db"], HoldingWorker.writer_id)
    if worker is None:
        # Nobody holds it, and this process runs no worker.
        monkeypatch.setattr(runner, "current_worker", lambda: None)
    else:
        lease.acquire(ready["db"], worker, now=time.time(), ttl=600)
    transaction.begin()
    try:
        with pytest.raises(StoreBindRefused):
            bind_new_store(portal, ready["db"], ready["settings"])
        assert read_marker(ready["directory"]) == "id-old"
        marker = build_store.load(portal)
        assert isinstance(marker, Marker) and marker.state == READY
        assert get_outbox(portal).build_progress() is None
    finally:
        transaction.abort()
        if worker is not None:
            lease.release(ready["db"], worker)
