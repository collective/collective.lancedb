"""A backend that reads a LanceDB directory and cannot write to it.

It reuses the reads of ``EmbeddedBackend``, with the connection and every
table handle wrapped in a proxy that lets through only the names in an
allowlist. Names are allowed, not forbidden: a write method added to
lancedb later is refused without anyone listing it.

It never creates the directory: a reader whose directory is missing (not
mounted yet, a wrong path) reports the backend as unavailable instead of
reading an empty directory of its own.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.interfaces import TableShape
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import CacheWrite
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import ChunkSetsResult
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.backend.records import WriteBatch

#: What the reads may use on the connection.
CONNECTION_NAMES = frozenset({"open_table", "list_tables"})

#: What the reads may use on a table handle. ``checkout_latest`` only moves
#: this process's handle to a newer version; it writes nothing.
TABLE_NAMES = frozenset(
    {
        "checkout_latest",
        "count_rows",
        "index_stats",
        "list_indices",
        "name",
        "schema",
        "search",
        "stats",
        "tokenize",
        "version",
    }
)


class _AllowList:
    """Lets through only the attributes named in ``allowed``."""

    def __init__(self, target: Any, allowed: frozenset[str], what: str) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_allowed", allowed)
        object.__setattr__(self, "_what", what)

    def __getattr__(self, name: str) -> Any:
        if name not in self._allowed:
            raise ReadOnlyError(f"{self._what}.{name} is not available to a reader")
        return getattr(self._target, name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise ReadOnlyError(f"{self._what} cannot be changed by a reader")


class _ReadOnlyConnection(_AllowList):
    def open_table(self, name: str) -> Any:
        return _AllowList(self._target.open_table(name), TABLE_NAMES, "table")


class ReadOnlyBackend(EmbeddedBackend):
    """``LanceBackend`` that only reads."""

    def __init__(self, uri: Path) -> None:
        super().__init__(uri)

    @property
    def read_only(self) -> bool:
        return True

    def _connect(self) -> Any:
        connection = super()._connect()
        return _ReadOnlyConnection(connection, CONNECTION_NAMES, "connection")

    # -- writes are refused -----------------------------------------------------

    def ensure_table(self, table: TableName) -> None:
        raise ReadOnlyError("a reader does not create tables")

    def drop_table(self, table: TableName) -> None:
        raise ReadOnlyError("a reader does not drop tables")

    def apply(self, table: TableName, batch: WriteBatch) -> BatchResult:
        raise ReadOnlyError("a reader does not write")

    def delete_rows(self, table: TableName, uids: Sequence[str]) -> int:
        raise ReadOnlyError("a reader does not delete")

    def maintain(
        self,
        table: TableName,
        policy: MaintenancePolicy,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> MaintenanceReport:
        raise ReadOnlyError("a reader does not maintain tables")

    def ensure_chunks_table(self, table: TableName, dimension: int) -> bool:
        raise ReadOnlyError("a reader does not create tables")

    def build_vector_index(self, table: TableName) -> str:
        raise ReadOnlyError("a reader does not make indexes")

    def add_document_columns(
        self,
        table: TableName,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        raise ReadOnlyError("a reader does not change tables")

    def add_chunk_columns(
        self,
        table: TableName,
        dimension: int,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        raise ReadOnlyError("a reader does not change tables")

    def reset_chunks_table(self, table: TableName, dimension: int) -> None:
        raise ReadOnlyError("a reader does not reset tables")

    def replace_chunk_sets(
        self, table: TableName, documents: TableName, items: Sequence[ChunkSet]
    ) -> ChunkSetsResult:
        raise ReadOnlyError("a reader does not write")

    def delete_chunks(self, table: TableName, uids: Sequence[str]) -> int:
        raise ReadOnlyError("a reader does not delete")

    def update_chunk_filters(
        self, table: TableName, updates: Sequence[FilterUpdate]
    ) -> int:
        raise ReadOnlyError("a reader does not write")

    def ensure_cache_table(
        self, table: TableName, dimension: int, metadata: bytes
    ) -> bool:
        raise ReadOnlyError("a reader does not create tables")

    def add_cache_rows(
        self, table: TableName, rows: Sequence[tuple[str, Sequence[float]]]
    ) -> CacheWrite:
        raise ReadOnlyError("a reader does not write")
