"""Concurrent transactions on one outbox (FileStorage resolves conflicts)."""

from __future__ import annotations

from typing import Any

import transaction

from collective.lancedb.indexing.outbox import Outbox

NOW = 1_800_000_000_000_000


def open_conn(db: Any) -> Any:
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    connection.manager = manager
    return connection


def test_install_creates_structure_before_first_write(file_db: Any) -> None:
    outbox = Outbox()
    for name in ("jobs", "pending", "by_uid", "dead", "pending_count"):
        assert getattr(outbox, name) is not None


def test_two_editors_adding_different_uids_both_commit(file_db: Any) -> None:
    setup = open_conn(file_db)
    setup.root()["outbox"] = Outbox()
    setup.manager.commit()
    first, second = open_conn(file_db), open_conn(file_db)
    first.root()["outbox"].add("u1", "upsert", now=NOW)
    second.root()["outbox"].add("u2", "delete", now=NOW)
    first.manager.commit()
    second.manager.commit()  # resolved, not a ConflictError
    check = open_conn(file_db)
    outbox = check.root()["outbox"]
    assert {work.uid for work in outbox.claim(10, now=NOW)} == {"u1", "u2"}
    assert outbox.pending_count() == 2
    for connection in (setup, first, second, check):
        connection.close()


def test_editor_add_and_worker_complete_resolve_or_conflict_cleanly(
    file_db: Any,
) -> None:
    from ZODB.POSException import ConflictError

    setup = open_conn(file_db)
    setup.root()["outbox"] = Outbox()
    setup.manager.commit()
    setup.root()["outbox"].add("u1", "upsert", now=NOW)
    setup.manager.commit()
    worker, editor = open_conn(file_db), open_conn(file_db)
    works = worker.root()["outbox"].claim(10, now=NOW)
    editor.root()["outbox"].add("u2", "upsert", now=NOW)
    editor.manager.commit()
    for work in works:
        worker.root()["outbox"].complete(work)
    try:
        worker.manager.commit()
    except ConflictError:
        # A conflict the BTrees cannot resolve: the worker's tick is undone
        # as a whole and the work is still there for the next tick.
        worker.manager.abort()
    check = open_conn(file_db)
    outbox = check.root()["outbox"]
    uids = {work.uid for work in outbox.claim(10, now=NOW)}
    assert "u2" in uids
    assert outbox.pending_count() == len(outbox.pending)
    for connection in (setup, worker, editor, check):
        connection.close()
