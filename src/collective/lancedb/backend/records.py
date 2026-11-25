"""The data that goes into and comes out of a backend.

Writes: a ``WriteBatch`` of upserts, deletes and filter updates, applied in
one commit, and its ``BatchResult``. Reads: ``UidPage``, ``RowState``,
``DuplicateReport`` and ``DocumentText``. Chunks: ``ChunkSet`` going in,
``VectorPage`` coming out. Maintenance: ``MaintenancePolicy``
and ``MaintenanceReport``.

All datetimes are timezone-aware; a naive datetime is a ``ValueError`` (a
naive local time stored as UTC would shift publication windows).
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from collections.abc import Sequence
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
    #: The version of the body and the contract number of the code that
    #: extracted it. None only on records read back from rows
    #: written before the columns existed.
    body_version: int | None = None
    body_contract: int | None = None
    #: When the document was made and last changed, as the catalog's
    #: indexes read them (UTC); None when it has none, and on rows written
    #: before the columns existed.
    created: datetime | None = None
    modified: datetime | None = None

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
        # A new document row carries its body version and contract:
        # checked here, before anything is read or written.
        if isinstance(item, DocumentRecord) and (
            item.body_version is None or item.body_contract is None
        ):
            raise ValueError("a document is written with its body version and contract")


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


# -- chunks -------------------------------------------------------------------


@dataclass(frozen=True)
class ChunkRow:
    """One chunk of a document's body, with its vector."""

    uid: str
    generation: str
    chunk_index: int
    #: Character positions in the body.
    source_start: int
    source_end: int
    vector: Sequence[float]
    #: The filter columns of the document row that was embedded.
    filters: FilterColumns
    #: The body version and contract number of that document row, and the
    #: number of rows of the set.
    body_version: int | None = None
    body_contract: int | None = None
    chunk_total: int | None = None
    #: The key of the chunk's text and of the model that made the vector
    #: (``vector.reuse``); None when it is not known. Written with the
    #: vector, always: a row's key says what its vector is.
    embedding_key: str | None = None
    #: Copied from the document row the chunks were made from.
    created: datetime | None = None
    modified: datetime | None = None

    def __post_init__(self) -> None:
        if not self.uid:
            raise ValueError("uid must not be empty")
        validate_generation(self.generation)
        if self.chunk_index < 0:
            raise ValueError("chunk_index must not be negative")
        if not 0 <= self.source_start <= self.source_end:
            raise ValueError("the source span must be within the body")
        if len(self.vector) == 0:
            raise ValueError("vector must not be empty")


@dataclass(frozen=True)
class ChunkSet:
    """Every chunk of one document; no rows means the document has none."""

    uid: str
    #: The generation of the document row whose body was embedded.
    generation: str
    rows: Sequence[ChunkRow]

    def __post_init__(self) -> None:
        if not self.uid:
            raise ValueError("uid must not be empty")
        validate_generation(self.generation)
        indexes = set()
        for row in self.rows:
            if row.uid != self.uid or row.generation != self.generation:
                raise ValueError("a chunk belongs to another document or generation")
            if (row.body_version, row.body_contract, row.chunk_total) != (
                self.rows[0].body_version,
                self.rows[0].body_contract,
                self.rows[0].chunk_total,
            ):
                raise ValueError("the chunks of a set carry different versions")
            if row.chunk_index in indexes:
                raise ValueError("a chunk index appears more than once")
            indexes.add(row.chunk_index)


@dataclass(frozen=True)
class ChunkSetsResult:
    """The result of ``replace_chunk_sets``."""

    rows_written: int
    #: The table version after the call (unchanged if nothing was written).
    version: int
    #: uids whose document row is newer than the set: nothing was written.
    skipped_stale: tuple[str, ...]
    #: uids without a document row, or with a tombstone: their chunks were
    #: removed.
    skipped_missing: tuple[str, ...]
    #: Rows the call removed: chunks of documents that are gone, and chunks
    #: a new set no longer has. A write to the table like the rows written.
    rows_removed: int = 0


@dataclass(frozen=True)
class VectorHit:
    uid: str
    generation: str
    chunk_index: int
    #: Cosine distance to the query: 0 for the same direction.
    distance: float
    source_start: int
    source_end: int
    #: The body version and contract number of the chunk row.
    body_version: int | None = None
    body_contract: int | None = None


@dataclass(frozen=True)
class VectorPage:
    #: Ordered by (distance, uid, chunk_index).
    hits: tuple[VectorHit, ...]
    #: True when every matching row at or after the offset is in ``hits``.
    exhausted: bool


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


# -- bounded key reads (reconciliation) ------------------------------------------


@dataclass(frozen=True)
class RowKey:
    """The keys of one documents row, without its text."""

    uid: str
    generation: str
    is_deleted: bool
    body_version: int | None
    body_contract: int | None


@dataclass(frozen=True)
class KeyPage:
    rows: tuple[RowKey, ...]
    #: The limit stopped the read: the last uid may have more rows.
    cut: bool


@dataclass(frozen=True)
class ChunkKey:
    """The keys of one chunks row, without its vector."""

    uid: str
    chunk_index: int
    generation: str
    body_version: int | None
    body_contract: int | None
    chunk_total: int | None


@dataclass(frozen=True)
class ChunkKeyPage:
    rows: tuple[ChunkKey, ...]
    #: The limit stopped the read: the last uid may have more rows.
    cut: bool


@dataclass(frozen=True)
class CacheWrite:
    """The result of ``add_cache_rows``."""

    #: Rows added to the table.
    inserted: int
    #: Rows whose key the table already had: left as they were.
    present: int
    #: Rows dropped because an earlier row of the same call had their key.
    duplicates: int
