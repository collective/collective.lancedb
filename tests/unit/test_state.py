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
