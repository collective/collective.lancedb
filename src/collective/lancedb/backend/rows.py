"""Rows of the documents table, and the plan of a write batch.

Every backend decides what a batch writes with ``plan_batch``, so the
generation rule, tombstones, filter updates and the repair of duplicated
uids have one definition. A backend only reads the current rows of the
batch's uids and carries out the plan.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkKey
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import DocumentText
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import RowKey
from collective.lancedb.backend.records import RowState
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import DERIVED_COLUMNS
from collective.lancedb.backend.schema import DOCUMENTS_SCHEMA

Row = dict[str, Any]

#: The smallest step of a stored timestamp.
_TICK = timedelta(microseconds=1)


def _with_derived(row: Row) -> Row:
    # Derived columns are rebuilt from their source on every write, so a row
    # rebuilt from a record never carries a stale or missing copy.
    for name, derived in DERIVED_COLUMNS.items():
        row[name] = derived.compute(row[derived.source])
    return row


def _filters(filters: FilterColumns) -> Row:
    return {
        "allowed_roles_and_users": list(filters.allowed_roles_and_users),
        "effective": filters.effective,
        "expires": filters.expires,
    }


def document_row(record: DocumentRecord, indexed_at: datetime) -> Row:
    # A new row always carries the version of its body and the contract it
    # was extracted by; a row without them would be written
    # but used by no search.
    if record.body_version is None or record.body_contract is None:
        raise ValueError("a document is written with its body version and contract")
    return _with_derived(
        {
            "site_id": record.site_id,
            "uid": record.uid,
            "generation": record.generation,
            "title": record.title,
            "description": record.description,
            "body": record.body,
            **_filters(record.filters),
            "is_deleted": False,
            "indexed_at": indexed_at,
            "body_version": record.body_version,
            "body_contract": record.body_contract,
            # A table without the columns drops them (``DATE_FIELDS``).
            "created": record.created,
            "modified": record.modified,
        }
    )


def tombstone_row(tombstone: Tombstone, indexed_at: datetime) -> Row:
    return _with_derived(
        {
            "site_id": tombstone.site_id,
            "uid": tombstone.uid,
            "generation": tombstone.generation,
            "title": "",
            "description": None,
            "body": "",
            "allowed_roles_and_users": [],
            "effective": None,
            "expires": None,
            "is_deleted": True,
            "indexed_at": indexed_at,
            "body_version": None,
            "body_contract": None,
            "created": None,
            "modified": None,
        }
    )


def filtered_row(
    row: Row, update: FilterUpdate, generation: str, indexed_at: datetime
) -> Row:
    """``row`` with new filter columns; its text is kept as it is."""
    new = dict(row)
    new.update(_filters(update.filters))
    new["generation"] = generation
    new["indexed_at"] = indexed_at
    return _with_derived(new)


def newest(rows: Sequence[Row]) -> Row:
    """The copy with the largest (generation, indexed_at)."""
    return max(rows, key=lambda row: (str(row["generation"]), row["indexed_at"]))


@dataclass(frozen=True)
class BatchPlan:
    outcomes: dict[str, Outcome]
    #: Rows of uids that are not duplicated, written with one merge_insert.
    rows: list[Row]
    #: One repaired row per duplicated uid, added as a new row first.
    repaired: list[Row]
    #: Duplicated uid -> indexed_at of its repaired row; the copies older
    #: than that are deleted after the repaired rows were added.
    cutoffs: dict[str, datetime]

    @property
    def repair(self) -> tuple[str, ...]:
        return tuple(self.cutoffs)

    @property
    def repaired_generations(self) -> dict[str, str]:
        """Duplicated uid -> generation of its repaired row."""
        return {str(row["uid"]): str(row["generation"]) for row in self.repaired}

    @property
    def rows_written(self) -> int:
        return len(self.rows) + len(self.repaired)


def _repair(
    item: DocumentRecord | Tombstone | FilterUpdate,
    copies: Sequence[Row],
    when: datetime,
) -> tuple[Row, Outcome]:
    # The repaired row is added before the copies are deleted, so at every
    # commit boundary the newest row with its text is in the table. Its
    # indexed_at is strictly larger than every copy's, which tells the
    # delete which rows to remove.
    keep = newest(copies)
    stamp = max(when, max(row["indexed_at"] for row in copies) + _TICK)
    generation = max(str(keep["generation"]), item.generation)
    if str(keep["generation"]) > item.generation:
        row, outcome = dict(keep), Outcome.SKIPPED_STALE
    elif isinstance(item, FilterUpdate):
        if keep["is_deleted"]:
            row, outcome = dict(keep), Outcome.SKIPPED_MISSING
        else:
            row = filtered_row(keep, item, generation, stamp)
            outcome = Outcome.WRITTEN
    elif isinstance(item, Tombstone):
        row, outcome = tombstone_row(item, stamp), Outcome.WRITTEN
    else:
        row, outcome = document_row(item, stamp), Outcome.WRITTEN
    row["generation"] = generation
    row["indexed_at"] = stamp
    return _with_derived(row), outcome


def plan_batch(batch: WriteBatch, current: Mapping[str, Sequence[Row]]) -> BatchPlan:
    """What to write for ``batch``, given the current rows of its uids.

    ``batch`` must have passed ``validate_batch``. ``current`` maps a uid to
    all of its rows (none, one, or several when the uid is duplicated).
    """
    outcomes: dict[str, Outcome] = {}
    rows: list[Row] = []
    repaired: list[Row] = []
    cutoffs: dict[str, datetime] = {}
    when = batch.indexed_at
    for item in batch.items():
        existing = list(current.get(item.uid, ()))
        if len(existing) > 1:
            fixed, outcomes[item.uid] = _repair(item, existing, when)
            repaired.append(fixed)
            cutoffs[item.uid] = fixed["indexed_at"]
            continue
        row = existing[0] if existing else None
        # One rule for every kind of work: only a newer row wins. The same
        # generation is written again, so a retry after an abort succeeds.
        if row is not None and str(row["generation"]) > item.generation:
            outcomes[item.uid] = Outcome.SKIPPED_STALE
            continue
        if isinstance(item, FilterUpdate):
            if row is None or row["is_deleted"]:
                # Never create a row without text. Only here may a filter
                # update end as missing: no row was read, or it is a
                # tombstone.
                outcomes[item.uid] = Outcome.SKIPPED_MISSING
                continue
            rows.append(filtered_row(row, item, item.generation, when))
        elif isinstance(item, Tombstone):
            # A tombstone is written even without a row, so that an older
            # upsert arriving later is skipped.
            rows.append(tombstone_row(item, when))
        else:
            rows.append(document_row(item, when))
        outcomes[item.uid] = Outcome.WRITTEN
    return BatchPlan(outcomes=outcomes, rows=rows, repaired=repaired, cutoffs=cutoffs)


#: The columns a record is written from; the derived columns are left out,
#: so a table whose derived columns differ from the code's can be read.
SOURCE_COLUMNS: tuple[str, ...] = tuple(DOCUMENTS_SCHEMA.names)
#: The columns that hold a document's text.
TEXT_COLUMNS: tuple[str, ...] = ("title", "description", "body")
#: The source columns without the text: what a read needs that only asks
#: which documents there are, at which generation and with which filters.
STATE_ONLY_COLUMNS: tuple[str, ...] = tuple(
    name for name in SOURCE_COLUMNS if name not in TEXT_COLUMNS
)


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def document_record(row: Row, *, with_body: bool = True) -> DocumentRecord:
    """The record a live row was written from.

    Without the body the text columns of the row are not looked at: the
    record has an empty title and body and no description.
    """
    return DocumentRecord(
        site_id=str(row["site_id"]),
        uid=str(row["uid"]),
        generation=str(row["generation"]),
        title=str(row["title"]) if with_body else "",
        description=row["description"] if with_body else None,
        body=str(row["body"]) if with_body else "",
        filters=FilterColumns(
            tuple(row["allowed_roles_and_users"] or ()),
            _aware(row["effective"]),
            _aware(row["expires"]),
        ),
        body_version=_optional_int(row.get("body_version")),
        body_contract=_optional_int(row.get("body_contract")),
        # Absent from a row of a table made before the dates.
        created=_aware(row.get("created")),
        modified=_aware(row.get("modified")),
    )


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)  # type: ignore[call-overload]


def check_read_records(limit: int) -> None:
    if limit < 1:
        raise ValueError("limit must be at least 1")


def selected_uids(
    uids_in_table: Iterable[str],
    *,
    after_uid: str | None,
    uids: Sequence[str] | None,
) -> list[str]:
    """The distinct uids a ``read_records`` call may return, in uid order."""
    wanted = None if uids is None else set(uids)
    return sorted(
        {
            uid
            for uid in uids_in_table
            if (after_uid is None or uid > after_uid)
            and (wanted is None or uid in wanted)
        }
    )


def live_newest(rows: Iterable[Row]) -> dict[str, Row]:
    """uid -> its newest row, for the uids whose newest row is not a
    tombstone (a duplicated uid counts once)."""
    grouped: dict[str, list[Row]] = {}
    for row in rows:
        grouped.setdefault(str(row["uid"]), []).append(row)
    found = {uid: newest(group) for uid, group in grouped.items()}
    return {uid: row for uid, row in found.items() if not row["is_deleted"]}


def row_state(rows: Sequence[Row]) -> RowState:
    top = newest(rows)
    return RowState(
        generation=str(top["generation"]),
        is_deleted=bool(top["is_deleted"]),
        indexed_at=top["indexed_at"],
        copies=len(rows),
    )


def document_text(row: Row, body_limit: int | None = None) -> DocumentText:
    body = str(row["body"])
    return DocumentText(
        uid=str(row["uid"]),
        generation=str(row["generation"]),
        title=str(row["title"]),
        description=row["description"],
        body=body if body_limit is None else body[:body_limit],
    )


def require_uids(predicate: Predicate, body_limit: int | None) -> None:
    """Checks of ``fetch_texts``: text is read for named uids only."""
    if predicate.uids is None:
        raise ValueError("fetch_texts needs the uids to read")
    if body_limit is not None and body_limit < 0:
        raise ValueError("body_limit must not be negative")


def check_key_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer of 1 or more")


def row_key(row: Row) -> RowKey:
    return RowKey(
        uid=str(row["uid"]),
        generation=str(row["generation"]),
        is_deleted=bool(row["is_deleted"]),
        body_version=_optional_int(row.get("body_version")),
        body_contract=_optional_int(row.get("body_contract")),
    )


def chunk_key(row: Row) -> ChunkKey:
    return ChunkKey(
        uid=str(row["uid"]),
        chunk_index=int(row["chunk_index"]),
        generation=str(row["generation"]),
        body_version=_optional_int(row.get("body_version")),
        body_contract=_optional_int(row.get("body_contract")),
        chunk_total=_optional_int(row.get("chunk_total")),
    )


#: The columns the key reads take.
ROW_KEY_COLUMNS = ["uid", "generation", "is_deleted", "body_version", "body_contract"]
CHUNK_KEY_COLUMNS = [
    "uid",
    "chunk_index",
    "generation",
    "body_version",
    "body_contract",
    "chunk_total",
]
