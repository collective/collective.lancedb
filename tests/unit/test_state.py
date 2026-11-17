"""The writer's state in the ZODB (spec 02)."""

from __future__ import annotations

from typing import Any

import transaction

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.indexing.state import WriterState

TABLE = TableName("documents__t")
T0 = 1_800_000_000.0


def test_publish_same_value_does_not_write(file_db: Any) -> None:
    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    try:
        state = connection.root()["state"] = WriterState()
        state.publish(TABLE, 3, now=T0)
        manager.commit()
        # Every tick publishes: the same version must not dirty the record
        # (a write per tick would conflict with readers and editors).
        state.publish(TABLE, 3, now=T0 + 60)
        assert not state._p_changed
        assert connection._registered_objects == []
        assert state.published() is not None
        assert state.published().written_at == T0
        state.publish(TABLE, 4, now=T0 + 61)
        assert state._p_changed
    finally:
        manager.abort()
        connection.close()


def test_publish_records_table_version_and_time() -> None:
    state = WriterState()
    assert state.published() is None
    state.publish(TABLE, 7, now=T0)
    published = state.published()
    assert published is not None
    assert (published.table, published.version, published.written_at) == (
        TABLE,
        7,
        T0,
    )


def test_bump_epoch() -> None:
    state = WriterState()
    state.publish(TABLE, 7, now=T0)
    assert state.published() is not None and state.published().epoch == 0
    assert state.bump_epoch() == 1
    assert state.bump_epoch() == 2
    assert state.published().epoch == 2  # readers see the new epoch


def test_takeover_time_is_kept_across_publish() -> None:
    state = WriterState()
    state.note_takeover(T0)
    state.publish(TABLE, 1, now=T0 + 5)
    state.publish(TABLE, 2, now=T0 + 9)
    assert state.takeover_at() == T0
