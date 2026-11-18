"""When the worker maintains a table.

A table is due when the rows written since its last maintenance reach
``optimize_rows``, when the writes reach ``optimize_writes``, or when rows
have waited unindexed for ``optimize_max_age`` seconds. A write of
documents not written since the last maintenance leaves a fragment
(writing the same document again does not add one): written one document
at a time, the rows stay far from ``optimize_rows`` while small fragments
pile up, and every write then costs more time and memory. The writes are
counted either way, as the bound. Counts live in the worker's memory;
after a start, ``seed`` takes the table's unindexed rows and its
fragments as the counts, so a restart does not lose the reason to
maintain.

This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

from dataclasses import dataclass

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import RETENTION_DEFAULT_SECONDS
from collective.lancedb.backend.records import MaintenanceReport


@dataclass(frozen=True)
class UpkeepSettings:
    optimize_rows: int = 1000
    optimize_max_age: float = 3600.0
    retention_seconds: float = RETENTION_DEFAULT_SECONDS
    #: Not a setting yet: to be measured against single-row writes (spec 03
    #: r1.9 5.1).
    optimize_writes: int = 150


@dataclass
class _Count:
    rows: int = 0
    #: When the oldest of the counted rows was written.
    since: float | None = None
    #: Writes of at least one row, each of which left a fragment.
    writes: int = 0


class UpkeepSchedule:
    def __init__(self, settings: UpkeepSettings | None = None) -> None:
        self.settings = settings or UpkeepSettings()
        self._counts: dict[TableName, _Count] = {}
        self._requested: set[TableName] = set()

    def seeded(self, table: TableName) -> bool:
        return table in self._counts

    def seed(
        self, table: TableName, unindexed: int, *, now: float, fragments: int = 1
    ) -> None:
        """Start counting from the table's unindexed rows and fragments
        (after a start): a maintained table has one fragment, and each
        write since added one."""
        if table not in self._counts:
            self._counts[table] = _Count(
                unindexed, now if unindexed else None, max(0, fragments - 1)
            )

    def note_written(self, table: TableName, rows: int, *, now: float) -> None:
        """``rows`` is ``BatchResult.rows_written`` (text, tombstones and
        filter updates alike)."""
        if rows <= 0:
            return
        count = self._counts.setdefault(table, _Count())
        count.rows += rows
        count.writes += 1
        if count.since is None:
            count.since = now

    def request(self, table: TableName) -> None:
        """An administrator asked for maintenance: due until it ran."""
        self._requested.add(table)

    def due(
        self, table: TableName, *, now: float, settings: UpkeepSettings | None = None
    ) -> bool:
        """``settings`` are the site's (read on every tick); the schedule's
        own when not given."""
        settings = settings or self.settings
        if table in self._requested:
            return True
        count = self._counts.get(table)
        if count is None:
            return False
        if count.writes >= settings.optimize_writes:
            return True
        if count.rows <= 0:
            return False
        if count.rows >= settings.optimize_rows:
            return True
        return count.since is not None and now - count.since >= (
            settings.optimize_max_age
        )

    def done(self, table: TableName, report: MaintenanceReport, *, now: float) -> None:
        """After maintenance that was not interrupted: count what is still
        unindexed."""
        left = report.unindexed_after
        self._counts[table] = _Count(left, now if left else None)
        self._requested.discard(table)
