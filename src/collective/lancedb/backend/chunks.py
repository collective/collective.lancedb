"""Rows of a chunks table, and what a write to it does.

Every backend decides with these functions what ``replace_chunk_sets`` and
``update_chunk_filters`` write and how search results are ordered, so the
rules have one definition. A backend only reads the rows it is asked for
and carries out the plan.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.backend.records import VectorPage
from collective.lancedb.backend.rows import Row
from collective.lancedb.backend.rows import newest

#: How vectors are compared.
DISTANCE = "cosine"

#: The key of a chunks row.
CHUNK_KEY = ["uid", "chunk_index"]
#: What a filter update reads of the rows it may change: never the vector.
CHUNK_STATE_COLUMNS = ["uid", "chunk_index", "generation"]
#: What a search returns of a row, beside its distance.
CHUNK_HIT_COLUMNS = [
    "uid",
    "generation",
    "chunk_index",
    "source_start",
    "source_end",
    "body_version",
    "body_contract",
]
#: What is read of the documents rows to decide a chunk write.
DOCUMENT_STATE_COLUMNS = ["uid", "site_id", "generation", "is_deleted", "indexed_at"]


@dataclass(frozen=True)
class ChunkPlan:
    #: The rows to write; a row with the same key is replaced.
    rows: list[Row]
    #: uids whose other rows are removed in the same commit: the leftovers
    #: of the written documents and every chunk of the cleared ones.
    replaced: tuple[str, ...]
    skipped_stale: tuple[str, ...]
    skipped_missing: tuple[str, ...]


def require_dimension(dimension: object) -> int:
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 1:
        raise ValueError("dimension must be an integer of 1 or more")
    return dimension


def require_distinct_uids(uids: Iterable[str]) -> list[str]:
    seen: list[str] = []
    known: set[str] = set()
    for uid in uids:
        if uid in known:
            raise ValueError("a uid appears more than once")
        known.add(uid)
        seen.append(uid)
    return seen


def chunk_row(site_id: str, row: ChunkRow) -> Row:
    return {
        "site_id": site_id,
        "uid": row.uid,
        "generation": row.generation,
        "chunk_index": row.chunk_index,
        "source_start": row.source_start,
        "source_end": row.source_end,
        "vector": [float(value) for value in row.vector],
        "allowed_roles_and_users": list(row.filters.allowed_roles_and_users),
        "effective": row.filters.effective,
        "expires": row.filters.expires,
        "body_version": row.body_version,
        "body_contract": row.body_contract,
        "chunk_total": row.chunk_total,
        # A table without the column drops it (``CHUNK_KEY_FIELD``).
        "embedding_key": row.embedding_key,
        "created": row.created,
        "modified": row.modified,
    }


def plan_chunk_sets(
    items: Sequence[ChunkSet],
    documents: Mapping[str, Sequence[Row]],
    dimension: int,
) -> ChunkPlan:
    """Decide what replacing these chunk sets writes.

    ``documents`` holds the current documents rows of the sets' uids, which
    are what counts. A set of another generation than its document row is
    not written (the body changed after it was embedded; the chunks stay
    as they are until the body that is there is embedded). A document
    without a row, or with a tombstone, loses its chunks.
    """
    rows: list[Row] = []
    replaced: list[str] = []
    stale: list[str] = []
    missing: list[str] = []
    for item in items:
        for row in item.rows:
            if len(row.vector) != dimension:
                raise ValueError(
                    f"a vector has {len(row.vector)} values; the table takes "
                    f"{dimension}"
                )
    for item in items:
        copies = documents.get(item.uid)
        document = newest(copies) if copies else None
        if document is None or document["is_deleted"]:
            missing.append(item.uid)
            replaced.append(item.uid)
        elif str(document["generation"]) != item.generation:
            # The set is not made of the row that is there: of an older one
            # (the document was written since) or of a newer one (the table
            # was taken back to older rows).
            stale.append(item.uid)
        else:
            replaced.append(item.uid)
            site_id = str(document["site_id"])
            rows.extend(chunk_row(site_id, row) for row in item.rows)
    return ChunkPlan(rows, tuple(replaced), tuple(stale), tuple(missing))


def plan_filter_updates(
    updates: Sequence[FilterUpdate], current: Iterable[Row]
) -> list[Row]:
    """The key, generation and filter columns to write for ``updates``.

    ``current`` holds the key and generation of the chunks rows of the
    updates' uids. A row newer than its update is left alone.
    """
    by_uid = {update.uid: update for update in updates}
    rows: list[Row] = []
    for row in current:
        update = by_uid.get(row["uid"])
        if update is None or str(row["generation"]) > update.generation:
            continue
        rows.append(
            {
                "uid": update.uid,
                "chunk_index": row["chunk_index"],
                "generation": update.generation,
                "allowed_roles_and_users": list(update.filters.allowed_roles_and_users),
                "effective": update.filters.effective,
                "expires": update.filters.expires,
            }
        )
    rows.sort(key=lambda row: (row["uid"], row["chunk_index"]))
    return rows


def generations_by_uid(rows: Iterable[Row]) -> dict[str, str]:
    """uid -> generation of its chunks.

    The smallest one if they differ, so that a document whose chunks were
    only partly updated does not look up to date.
    """
    found: dict[str, str] = {}
    for row in rows:
        uid, generation = str(row["uid"]), str(row["generation"])
        if uid not in found or generation < found[uid]:
            found[uid] = generation
    return found


def require_search_arguments(
    query: Sequence[float], dimension: int, limit: int, offset: int
) -> None:
    if len(query) != dimension:
        raise ValueError(
            f"the query has {len(query)} values; the table takes {dimension}"
        )
    if limit < 1:
        raise ValueError("limit must be 1 or more")
    if offset < 0:
        raise ValueError("offset must not be negative")


def cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    """1 - cosine similarity; 1 when a vector has no direction."""
    norms = math.hypot(*left) * math.hypot(*right)
    if norms == 0.0:
        return 1.0
    return 1.0 - math.fsum(a * b for a, b in zip(left, right, strict=True)) / norms


def vector_page(
    scored: Iterable[tuple[float, Row]], *, limit: int, offset: int
) -> VectorPage:
    """Order the nearest rows and cut the page.

    ``scored`` holds at least the ``offset + limit + 1`` nearest matching
    rows if there are that many.
    """
    hits = sorted(
        (
            VectorHit(
                uid=str(row["uid"]),
                generation=str(row["generation"]),
                chunk_index=int(row["chunk_index"]),
                distance=float(distance),
                source_start=int(row["source_start"]),
                source_end=int(row["source_end"]),
                body_version=_optional_int(row.get("body_version")),
                body_contract=_optional_int(row.get("body_contract")),
            )
            for distance, row in scored
        ),
        key=lambda hit: (hit.distance, hit.uid, hit.chunk_index),
    )
    return VectorPage(
        hits=tuple(hits[offset : offset + limit]),
        exhausted=len(hits) <= offset + limit,
    )


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)  # type: ignore[call-overload]
