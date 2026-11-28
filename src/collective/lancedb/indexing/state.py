"""What the writer records in the ZODB for readers: the latest version.

The writer publishes the version it wrote, in the transaction of the tick
and after maintenance; readers compare it with the version they have open.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from persistent import Persistent

from collective.lancedb.backend.interfaces import TableName


@dataclass(frozen=True)
class PublishedVersion:
    """The latest version of a table, as the writer published it."""

    table: TableName
    version: int
    #: When the writer published it (epoch seconds).
    written_at: float
    #: The store's generation: it moves when the writer finds that versions
    #: were lost, so readers drop handles of versions that no longer exist,
    #: and when a rollback takes an older table back, so that what was
    #: derived from newer rows is checked again.
    epoch: int


WRITER_STATE_KEY = "collective.lancedb.writer_state"


class WriterState(Persistent):
    """The latest version the writer published for a site's table.

    The class path is stored in the database: do not move this module.
    """

    def __init__(self) -> None:
        self.table: str | None = None
        self.version: int | None = None
        self.written_at: float | None = None
        self.epoch = 0
        self.takeover: float | None = None

    def publish(self, table: TableName, version: int, *, now: float) -> None:
        """Record ``version`` of ``table``; nothing is written when unchanged."""
        if self.table == table and self.version == version:
            return
        self.table = table
        self.version = version
        self.written_at = now

    def published(self) -> PublishedVersion | None:
        if self.table is None or self.version is None or self.written_at is None:
            return None
        return PublishedVersion(
            TableName(self.table), self.version, self.written_at, self.epoch
        )

    def bump_epoch(self) -> int:
        """Versions were lost, or an older table was taken back: readers
        drop their handles and derived data is checked again."""
        self.epoch += 1
        return self.epoch

    def note_takeover(self, now: float) -> None:
        """When an expired lease was taken over."""
        self.takeover = now

    def takeover_at(self) -> float | None:
        return self.takeover


def get_writer_state(site: Any) -> WriterState | None:
    from zope.annotation.interfaces import IAnnotations

    state = IAnnotations(site).get(WRITER_STATE_KEY)
    return state if isinstance(state, WriterState) else None


def ensure_writer_state(site: Any) -> WriterState:
    from zope.annotation.interfaces import IAnnotations

    annotations = IAnnotations(site)
    state = annotations.get(WRITER_STATE_KEY)
    if not isinstance(state, WriterState):
        state = WriterState()
        annotations[WRITER_STATE_KEY] = state
    return state
