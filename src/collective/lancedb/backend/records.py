"""The data that goes into and comes out of a backend.

Writes: a ``WriteBatch`` of upserts, deletes and filter updates, applied in
one commit, and its ``BatchResult``. Reads: ``UidPage``, ``RowState``,
``DuplicateReport`` and ``DocumentText``. Maintenance: ``MaintenancePolicy``
and ``MaintenanceReport``.

All datetimes are timezone-aware; a naive datetime is a ``ValueError`` (a
naive local time stored as UTC would shift publication windows).
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from collective.lancedb.generation import validate_generation

#: The shortest retention of old table versions that maintenance accepts, in
#: seconds. Readers on other hosts may still read a version this old.
RETENTION_MIN_SECONDS = 300

#: The default retention of old table versions, in seconds.
RETENTION_DEFAULT_SECONDS = 900


def _require_item(site_id: str, uid: str, generation: str) -> None:
    # Checked when the item is made, so that one bad item fails only the
    # work that made it, not the whole batch.
    if not site_id:
        raise ValueError("site_id must not be empty")
    if not uid:
        raise ValueError("uid must not be empty")
    validate_generation(generation)


def require_aware(name: str, value: datetime | None) -> None:
    """Raise ``ValueError`` if ``value`` is a naive datetime."""
    if value is not None and (
        value.tzinfo is None or value.tzinfo.utcoffset(value) is None
    ):
        raise ValueError(f"{name} must be timezone-aware")


# -- writes -----------------------------------------------------------------


@dataclass(frozen=True)
class FilterColumns:
    """The columns that searches filter on and that ACL updates may change."""

    allowed_roles_and_users: tuple[str, ...]
    effective: datetime | None
    expires: datetime | None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed_roles_and_users, tuple):
            raise TypeError("allowed_roles_and_users must be a tuple")
        require_aware("effective", self.effective)
        require_aware("expires", self.expires)


@dataclass(frozen=True)
class DocumentRecord:
    """One document with its text, as the indexer extracted it."""

    site_id: str
    uid: str
    generation: str
    title: str
    description: str | None
    body: str
    filters: FilterColumns

    def __post_init__(self) -> None:
        _require_item(self.site_id, self.uid, self.generation)


@dataclass(frozen=True)
class Tombstone:
    """The document was deleted."""

    site_id: str
    uid: str
    generation: str

    def __post_init__(self) -> None:
        _require_item(self.site_id, self.uid, self.generation)


@dataclass(frozen=True)
class FilterUpdate:
    """Only the filter columns of the document changed (its ACL or dates)."""

    site_id: str
    uid: str
    generation: str
    filters: FilterColumns

    def __post_init__(self) -> None:
        _require_item(self.site_id, self.uid, self.generation)


@dataclass(frozen=True, kw_only=True)
class WriteBatch:
    """The work of one worker tick, written in one commit."""

    upserts: tuple[DocumentRecord, ...] = ()
    deletes: tuple[Tombstone, ...] = ()
    filter_updates: tuple[FilterUpdate, ...] = ()
    indexed_at: datetime

    def __post_init__(self) -> None:
        require_aware("indexed_at", self.indexed_at)

    def items(self) -> tuple[DocumentRecord | Tombstone | FilterUpdate, ...]:
        """Every item of the batch, upserts first."""
        return (*self.upserts, *self.deletes, *self.filter_updates)


def validate_batch(batch: WriteBatch) -> None:
    """Check a batch before anything is read or written.

    Every item belongs to the same site and each uid appears at most once
    (folding work for the same uid is the outbox's job). The items checked
    themselves when they were made.
    """
    seen: set[str] = set()
    sites: set[str] = set()
    for item in batch.items():
        # A table holds one site; rows are matched by uid alone, so a batch
        # mixing sites could replace another site's row.
        sites.add(item.site_id)
        if len(sites) > 1:
            raise ValueError("the items of a batch belong to more than one site")
        if item.uid in seen:
            raise ValueError("a uid appears more than once in the batch")
        seen.add(item.uid)


class Outcome(enum.Enum):
    """What happened to one uid of a batch."""

    WRITTEN = "written"
    #: The row has a newer generation.
    SKIPPED_STALE = "skipped_stale"
    #: A filter update for a uid without a row, or with a tombstone.
    SKIPPED_MISSING = "skipped_missing"


@dataclass(frozen=True)
class BatchResult:
    """The result of ``apply``."""

    #: uid -> outcome, for every uid of the batch.
    outcomes: Mapping[str, Outcome]
    #: The table version after the batch (unchanged if nothing was written).
    version: int
    rows_written: int
    #: uids that had several rows; they were removed before writing.
    repaired_duplicates: tuple[str, ...]


# -- reads ------------------------------------------------------------------


@dataclass(frozen=True)
class UidPage:
    uids: tuple[str, ...]
    #: True when every matching row was read; never inferred from a count.
    exhausted: bool


@dataclass(frozen=True)
class RowState:
    """The bookkeeping of one uid, without its text."""

    #: The largest generation when the uid has several rows.
    generation: str
    is_deleted: bool
    indexed_at: datetime
    #: Number of rows with this uid; 1 is normal.
    copies: int


@dataclass(frozen=True)
class DuplicateReport:
    #: uids with more than one row, in name order, up to the limit.
    uids: tuple[str, ...]
    truncated: bool
    scanned_rows: int


@dataclass(frozen=True)
class DocumentText:
    """The text of a document that passed the final authorization."""

    uid: str
    generation: str
    title: str
    description: str | None
    body: str


# -- maintenance ------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class MaintenancePolicy:
    """How to maintain a table. ``retention_seconds`` has no default."""

    retention_seconds: float
    merge_segments_above: int = 8
    merge_segments: int = 8
    compact_fragments_above: int = 20
    compact_target_rows: int = 100_000
    #: Only for a table nobody reads yet (a table being rebuilt).
    allow_zero_retention: bool = False

    def __post_init__(self) -> None:
        if self.retention_seconds == 0 and self.allow_zero_retention:
            return
        if self.retention_seconds < RETENTION_MIN_SECONDS:
            raise ValueError(
                f"retention_seconds must be at least {RETENTION_MIN_SECONDS}"
            )


@dataclass(frozen=True)
class StepResult:
    name: Literal["index", "merge", "compact", "cleanup"]
    ran: bool
    #: Not called because maintenance was interrupted (not a failure).
    skipped: bool
    seconds: float
    #: The type name of the exception, if the step failed.
    error: str | None


@dataclass(frozen=True)
class MaintenanceReport:
    table: str
    version_before: int
    version_after: int
    unindexed_before: int
    unindexed_after: int
    versions_removed: int
    steps: tuple[StepResult, ...]
    #: should_continue said no; the remaining steps were not called.
    interrupted: bool = False
