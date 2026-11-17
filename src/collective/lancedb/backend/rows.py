"""Rows of the documents table, and the plan of a write batch.

Every backend decides what a batch writes with ``plan_batch``, so the
generation rule, tombstones, filter updates and the repair of duplicated
uids have one definition. A backend only reads the current rows of the
batch's uids and carries out the plan.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import DocumentText
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import RowState
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import DERIVED_COLUMNS

Row = dict[str, Any]


def _with_derived(row: Row) -> Row:
    # Derived columns are rebuilt from their source on every write, so a row
    # rebuilt from a record never carries a stale or missing copy.
    for name, derived in DERIVED_COLUMNS.items():
        row[name] = derived.transform(row[derived.source])
    return row


def _filters(filters: FilterColumns) -> Row:
    return {
        "allowed_roles_and_users": list(filters.allowed_roles_and_users),
        "effective": filters.effective,
        "expires": filters.expires,
    }


def document_row(record: DocumentRecord, indexed_at: datetime) -> Row:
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
    return max(rows, key=lambda row: str(row["generation"]))


@dataclass(frozen=True)
class BatchPlan:
    outcomes: dict[str, Outcome]
    #: Rows to write (insert, or replace the row with the same uid).
    rows: list[Row]
    #: uids whose rows are all removed before ``rows`` are written.
    repair: tuple[str, ...]


def plan_batch(batch: WriteBatch, current: Mapping[str, Sequence[Row]]) -> BatchPlan:
    """What to write for ``batch``, given the current rows of its uids.

    ``batch`` must have passed ``validate_batch``. ``current`` maps a uid to
    all of its rows (none, one, or several when the uid is duplicated).
    """
    outcomes: dict[str, Outcome] = {}
    rows: list[Row] = []
    repair: list[str] = []
    when = batch.indexed_at
    for item in batch.items():
        existing = list(current.get(item.uid, ()))
        if len(existing) > 1:
            # A duplicated uid: its rows are removed first and one row is
            # written back. The generation rule applies to the newest copy;
            # when that copy wins, it is the row written back.
            repair.append(item.uid)
            keep = newest(existing)
            if str(keep["generation"]) > item.generation:
                rows.append(dict(keep))
                outcomes[item.uid] = Outcome.SKIPPED_STALE
                continue
            if isinstance(item, FilterUpdate):
                if keep["is_deleted"]:
                    rows.append(dict(keep))
                    outcomes[item.uid] = Outcome.SKIPPED_MISSING
                    continue
                rows.append(filtered_row(keep, item, item.generation, when))
            elif isinstance(item, Tombstone):
                rows.append(tombstone_row(item, when))
            else:
                rows.append(document_row(item, when))
            outcomes[item.uid] = Outcome.WRITTEN
            continue
        row = existing[0] if existing else None
        # One rule for every kind of work: only a newer row wins. The same
        # generation is written again, so a retry after an abort succeeds.
        if row is not None and str(row["generation"]) > item.generation:
            outcomes[item.uid] = Outcome.SKIPPED_STALE
            continue
        if isinstance(item, FilterUpdate):
            if row is None or row["is_deleted"]:
                # Never create a row without text.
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
    return BatchPlan(outcomes=outcomes, rows=rows, repair=tuple(repair))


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
