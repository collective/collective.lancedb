"""What the writer records in the ZODB for readers: the latest version.

Only the record's shape is here so far; the persistent ``WriterState``
that holds it comes with the worker.
"""

from __future__ import annotations

from dataclasses import dataclass

from collective.lancedb.backend.interfaces import TableName


@dataclass(frozen=True)
class PublishedVersion:
    """The latest version of a table, as the writer published it."""

    table: TableName
    version: int
    #: When the writer published it (epoch seconds).
    written_at: float
    #: The store's generation: it moves when the writer finds that versions
    #: were lost, so readers drop handles of versions that no longer exist.
    epoch: int
