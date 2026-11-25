"""An in-memory backend for tests.

It keeps, per table, a list of rows and a version number that grows by one
per commit, like a LanceDB table. Filters are evaluated with
``predicate_matches``; the contract tests run the same tests against this
backend and the real one, so the two cannot drift apart unnoticed.

Tests must not look inside it: they check results through the contract's
methods (``row_states``, ``list_uids``, ``fetch_texts``).

It has no full-text index: which word matches which row is checked with the
real backend only. ``match_uids`` returns the uids a test scripted with
``script_matches`` that also match the predicate, so the layers above can be
tested with the fake for everything but the words.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field

import pyarrow as pa

from collective.lancedb.backend import vector_index
from collective.lancedb.backend.cache import cache_width
from collective.lancedb.backend.cache import distinct_rows
from collective.lancedb.backend.cache import require_cache_keys
from collective.lancedb.backend.chunks import cosine_distance
from collective.lancedb.backend.chunks import generations_by_uid
from collective.lancedb.backend.chunks import plan_chunk_sets
from collective.lancedb.backend.chunks import plan_filter_updates
from collective.lancedb.backend.chunks import require_dimension
from collective.lancedb.backend.chunks import require_distinct_uids
from collective.lancedb.backend.chunks import require_search_arguments
from collective.lancedb.backend.chunks import vector_page
from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.errors import WriteStopped
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.interfaces import TableShape
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import chunk_predicate_matches
from collective.lancedb.backend.predicate import predicate_matches
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import CacheWrite
from collective.lancedb.backend.records import ChunkKeyPage
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import ChunkSetsResult
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import DocumentText
from collective.lancedb.backend.records import DuplicateReport
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import KeyPage
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.backend.records import RowState
from collective.lancedb.backend.records import StepResult
from collective.lancedb.backend.records import UidPage
from collective.lancedb.backend.records import VectorPage
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.records import validate_batch
from collective.lancedb.backend.rows import Row
from collective.lancedb.backend.rows import check_key_limit
from collective.lancedb.backend.rows import check_read_records
from collective.lancedb.backend.rows import chunk_key
from collective.lancedb.backend.rows import document_record
from collective.lancedb.backend.rows import document_text
from collective.lancedb.backend.rows import live_newest
from collective.lancedb.backend.rows import newest
from collective.lancedb.backend.rows import plan_batch
from collective.lancedb.backend.rows import require_uids
from collective.lancedb.backend.rows import row_key
from collective.lancedb.backend.rows import row_state
from collective.lancedb.backend.rows import selected_uids
from collective.lancedb.backend.schema import CACHE_METADATA_KEY
from collective.lancedb.backend.schema import CHUNK_KEY_FIELD
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import cache_schema
from collective.lancedb.backend.schema import chunk_table_shape
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import document_table_shape
from collective.lancedb.backend.schema import missing_fields
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.backend.vector_index import VectorIndexState
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.fulltext import FullTextResult

_chunk_table_shape = chunk_table_shape


def _in_schema(row: Row, schema: pa.Schema) -> Row:
    """The row with the columns the table has only, as LanceDB writes it."""
    names = set(schema.names)
    return {key: value for key, value in row.items() if key in names}


def _add_missing(state: _Table, current: pa.Schema) -> None:
    added = missing_fields(state.schema, current)
    for added_field in added:
        state.schema = state.schema.append(added_field)
    state.rows = [{**row, **dict.fromkeys(added.names)} for row in state.rows]
    state.version += 1


@dataclass
class _Table:
    schema: pa.Schema
    rows: list[Row] = field(default_factory=list)
    version: int = 1
    unindexed: int = 0
    #: As LanceDB: each write of rows adds one, compaction makes one.
    fragments: int = 0
    #: Index name -> segments, as LanceDB names them: an optimization adds
    #: one to every index when rows wait, and merges an index above the
    #: policy's limit.
    segments: dict[str, int] = field(
        default_factory=lambda: {f"{spec.column}_idx": 1 for spec in INDEX_PLAN}
    )
    #: What a build of the vector index reported (chunks tables only).
    vector_index: VectorIndexState | None = None

    def by_uid(self, uids: Sequence[str]) -> dict[str, list[Row]]:
        wanted = set(uids)
        found: dict[str, list[Row]] = {}
        for row in self.rows:
            if row["uid"] in wanted:
                found.setdefault(row["uid"], []).append(row)
        return found


@dataclass(frozen=True)
class _Script:
    uids: tuple[str, ...]
    reason: str | None = None
    error: Exception | None = None


class FakeBackend:
    """``LanceBackend`` in memory.

    ``FakeBackend(read_only=True, source=other)`` reads the tables of
    ``other`` and refuses every write, like a reader process.
    """

    def __init__(
        self, *, read_only: bool = False, source: FakeBackend | None = None
    ) -> None:
        if source is not None and not read_only:
            raise ValueError("a fake that reads another fake must be read-only")
        self._read_only = read_only
        self._tables: dict[TableName, _Table] = (
            source._tables if source is not None else {}
        )
        self._scripts: dict[TableName, _Script] = (
            source._scripts if source is not None else {}
        )
        #: The (table, predicate, node) of every match_uids call, for tests
        #: that check what a caller asked for.
        self.match_calls: list[tuple[TableName, Predicate, TextQuery]] = []
        self._lock = threading.RLock()
        #: Test hook: names of points where the next write stops once.
        self._fail_once: set[str] = set()

    @property
    def read_only(self) -> bool:
        return self._read_only

    def _writable(self) -> None:
        if self._read_only:
            raise ReadOnlyError("this backend is read-only")

    def _table(self, table: TableName) -> _Table:
        found = self._tables.get(table)
        if found is None:
            raise TableMissing(f"table {table} does not exist")
        return found

    # -- tables ---------------------------------------------------------------

    def table_exists(self, table: TableName) -> bool:
        return table in self._tables

    def ensure_table(self, table: TableName) -> None:
        self._writable()
        with self._lock:
            existing = self._tables.get(table)
            if existing is None:
                self._tables[table] = _Table(schema=table_schema())
            elif document_table_shape(existing.schema) == "other":
                raise SchemaMismatch(f"table {table} has other columns")

    def document_table_shape(self, table: TableName) -> TableShape:
        with self._lock:
            existing = self._tables.get(table)
            if existing is None:
                return "missing"
            return document_table_shape(existing.schema)

    def add_document_columns(
        self,
        table: TableName,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        self._writable()
        if may_continue is not None and not may_continue():
            raise WriteStopped(f"the dates of {table} were not added")
        with self._lock:
            state = self._table(table)
            if document_table_shape(state.schema) == "older":
                _add_missing(state, table_schema())
            return document_table_shape(state.schema)

    def list_tables(self) -> list[TableName]:
        return sorted(self._tables)

    def drop_table(self, table: TableName) -> None:
        self._writable()
        with self._lock:
            self._tables.pop(table, None)

    # -- writes ---------------------------------------------------------------

    def apply(self, table: TableName, batch: WriteBatch) -> BatchResult:
        self._writable()
        validate_batch(batch)
        with self._lock:
            state = self._table(table)
            uids = [item.uid for item in batch.items()]
            plan = plan_batch(batch, state.by_uid(uids))
            if plan.repaired:
                state.rows.extend(
                    _in_schema(row, state.schema) for row in plan.repaired
                )
                state.version += 1
                state.fragments += 1
                state.unindexed += len(plan.repaired)
                self._fail_point("repair_delete")
                state.rows = [
                    row
                    for row in state.rows
                    if not (
                        row["uid"] in plan.cutoffs
                        and row["indexed_at"] < plan.cutoffs[row["uid"]]
                        and str(row["generation"])
                        <= plan.repaired_generations[row["uid"]]
                    )
                ]
                state.version += 1
                self._fail_point("after_repair_delete")
            if plan.rows:
                written = {row["uid"] for row in plan.rows}
                state.rows = [row for row in state.rows if row["uid"] not in written]
                state.rows.extend(_in_schema(row, state.schema) for row in plan.rows)
                state.version += 1
                state.fragments += 1
                state.unindexed += len(plan.rows)
            return BatchResult(
                outcomes=plan.outcomes,
                version=state.version,
                rows_written=plan.rows_written,
                repaired_duplicates=plan.repair,
            )

    def delete_rows(self, table: TableName, uids: Sequence[str]) -> int:
        self._writable()
        with self._lock:
            state = self._table(table)
            wanted = set(uids)
            kept = [row for row in state.rows if row["uid"] not in wanted]
            removed = len(state.rows) - len(kept)
            if removed:
                state.rows = kept
                state.version += 1
            return removed

    # -- reads ----------------------------------------------------------------

    def list_uids(
        self, table: TableName, predicate: Predicate, *, limit: int
    ) -> UidPage:
        state = self._table(table)
        uids = sorted(
            {row["uid"] for row in state.rows if predicate_matches(predicate, row)}
        )
        return UidPage(uids=tuple(uids[:limit]), exhausted=len(uids) <= limit)

    def match_uids(
        self,
        table: TableName,
        predicate: Predicate,
        node: TextQuery,
        *,
        current: CurrentVersions,
        deadline: float | None = None,
        with_scores: bool = False,
    ) -> FullTextResult:
        """The scripted uids, in their order, that match ``predicate``.
        No scores: the fake does not rank (``with_scores`` is ignored).

        The words of ``node`` are not looked at. A uid matches only through
        a row that ``current`` accepts.
        """
        if not isinstance(node, Term | Phrase | Not | All | AnyOf):
            raise ValueError("node must be a text query")
        self.match_calls.append((table, predicate, node))
        state = self._table(table)
        script = self._scripts.get(table, _Script(()))
        if script.error is not None:
            raise script.error
        if script.reason is not None:
            return FullTextResult(complete=False, reason=script.reason)
        matching = {
            row["uid"]
            for row in state.rows
            if predicate_matches(predicate, row)
            and current.accepts(row["uid"], row["body_version"], row["body_contract"])
        }
        ordered = [uid for uid in dict.fromkeys(script.uids) if uid in matching]
        return FullTextResult(
            complete=True,
            ranks={uid: rank for rank, uid in enumerate(ordered, start=1)},
        )

    def row_states(self, table: TableName, uids: Sequence[str]) -> dict[str, RowState]:
        found = self._table(table).by_uid(uids)
        return {uid: row_state(rows) for uid, rows in found.items()}

    def count_rows(self, table: TableName) -> int:
        return len(self._table(table).rows)

    def fragment_count(self, table: TableName) -> int:
        return self._table(table).fragments

    def unindexed_rows(self, table: TableName) -> int:
        return self._table(table).unindexed

    def index_segments(self, table: TableName) -> dict[str, int]:
        return dict(self._table(table).segments)

    def find_duplicate_uids(self, table: TableName, *, limit: int) -> DuplicateReport:
        state = self._table(table)
        counts: dict[str, int] = {}
        for row in state.rows:
            counts[row["uid"]] = counts.get(row["uid"], 0) + 1
        duplicated = sorted(uid for uid, count in counts.items() if count > 1)
        return DuplicateReport(
            uids=tuple(duplicated[:limit]),
            truncated=len(duplicated) > limit,
            scanned_rows=len(state.rows),
        )

    def read_records(
        self,
        table: TableName,
        site_id: str,
        *,
        after_uid: str | None = None,
        uids: Sequence[str] | None = None,
        limit: int,
        with_body: bool = True,
    ) -> list[DocumentRecord]:
        check_read_records(limit)
        rows = [row for row in self._table(table).rows if row["site_id"] == site_id]
        live = live_newest(rows)
        chosen = selected_uids(live, after_uid=after_uid, uids=uids)
        return [
            document_record(live[uid], with_body=with_body) for uid in chosen[:limit]
        ]

    def row_keys(self, table: TableName, site_id: str) -> list[tuple[str, str]]:
        rows = [row for row in self._table(table).rows if row["site_id"] == site_id]
        live = live_newest(rows)
        return [(uid, str(live[uid]["generation"])) for uid in sorted(live)]

    def fetch_texts(
        self,
        table: TableName,
        predicate: Predicate,
        *,
        current: CurrentVersions,
        body_limit: int | None = None,
    ) -> dict[str, DocumentText]:
        require_uids(predicate, body_limit)
        state = self._table(table)
        matching: dict[str, list[Row]] = {}
        for row in state.rows:
            if predicate_matches(predicate, row) and current.accepts(
                row["uid"], row["body_version"], row["body_contract"]
            ):
                matching.setdefault(row["uid"], []).append(row)
        return {
            uid: document_text(newest(rows), body_limit)
            for uid, rows in matching.items()
        }

    # -- chunks ---------------------------------------------------------------

    def _chunks(self, table: TableName) -> tuple[_Table, int]:
        state = self._table(table)
        if "vector" not in state.schema.names:
            raise SchemaMismatch(f"table {table} is not a chunks table")
        return state, int(state.schema.field("vector").type.list_size)

    def ensure_chunks_table(self, table: TableName, dimension: int) -> bool:
        self._writable()
        schema = chunks_schema(require_dimension(dimension))
        with self._lock:
            existing = self._tables.get(table)
            if existing is None:
                self._tables[table] = _Table(schema=schema)
                return True
            if _chunk_table_shape(existing.schema, dimension) == "other":
                raise SchemaMismatch(f"table {table} has other columns")
            return False

    def chunk_table_shape(self, table: TableName, dimension: int) -> TableShape:
        require_dimension(dimension)
        with self._lock:
            existing = self._tables.get(table)
            if existing is None:
                return "missing"
            return _chunk_table_shape(existing.schema, dimension)

    def add_chunk_columns(
        self,
        table: TableName,
        dimension: int,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        self._writable()
        require_dimension(dimension)
        if may_continue is not None and not may_continue():
            raise WriteStopped(f"the column of {table} was not added")
        with self._lock:
            state = self._table(table)
            if _chunk_table_shape(state.schema, dimension) == "older":
                _add_missing(state, chunks_schema(dimension))
            return _chunk_table_shape(state.schema, dimension)

    def chunk_vectors(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> dict[str, dict[str, list[float]]]:
        check_key_limit(limit)
        name = CHUNK_KEY_FIELD.name
        with self._lock:
            state, _ = self._chunks(table)
            if name not in state.schema.names:
                return {}
            wanted = set(uids)
            rows = [
                row
                for row in state.rows
                if row["uid"] in wanted and row.get(name) is not None
            ][:limit]
        found: dict[str, dict[str, list[float]]] = {}
        for row in rows:
            found.setdefault(row["uid"], {})[row[name]] = list(row["vector"])
        return found

    def reset_chunks_table(self, table: TableName, dimension: int) -> None:
        self._writable()
        schema = chunks_schema(require_dimension(dimension))
        with self._lock:
            existing = self._tables.get(table)
            if existing is not None:
                self._chunks(table)
            version = existing.version + 1 if existing is not None else 1
            self._tables[table] = _Table(schema=schema, version=version)

    def replace_chunk_sets(
        self, table: TableName, documents: TableName, items: Sequence[ChunkSet]
    ) -> ChunkSetsResult:
        self._writable()
        uids = require_distinct_uids(item.uid for item in items)
        with self._lock:
            state, dimension = self._chunks(table)
            plan = plan_chunk_sets(
                items, self._table(documents).by_uid(uids), dimension
            )
            removed = 0
            if plan.replaced:
                replaced = set(plan.replaced)
                kept = {(row["uid"], row["chunk_index"]) for row in plan.rows}
                bounds = {item.uid: item.generation for item in items}
                # Chunks newer than the set (left from a table that was
                # taken back) are removed as a whole before the set is
                # written; of the others, those the set no longer has.
                ahead = {
                    row["uid"]
                    for row in state.rows
                    if row["uid"] in replaced
                    and row["uid"] not in plan.skipped_missing
                    and row["generation"] > bounds[row["uid"]]
                }
                removed = sum(
                    1
                    for row in state.rows
                    if row["uid"] in replaced
                    and (
                        row["uid"] in ahead
                        or (row["uid"], row["chunk_index"]) not in kept
                    )
                )
                state.rows = [row for row in state.rows if row["uid"] not in replaced]
                # Columns the table does not have are dropped, as LanceDB
                # drops them.
                names = set(state.schema.names)
                state.rows.extend(
                    {key: value for key, value in row.items() if key in names}
                    for row in plan.rows
                )
                state.version += 1
                state.fragments += 1
                state.unindexed += len(plan.rows)
            return ChunkSetsResult(
                rows_removed=removed,
                rows_written=len(plan.rows),
                version=state.version,
                skipped_stale=plan.skipped_stale,
                skipped_missing=plan.skipped_missing,
            )

    def delete_chunks(self, table: TableName, uids: Sequence[str]) -> int:
        self._writable()
        with self._lock:
            self._chunks(table)
            return self.delete_rows(table, uids)

    def update_chunk_filters(
        self, table: TableName, updates: Sequence[FilterUpdate]
    ) -> int:
        self._writable()
        uids = set(require_distinct_uids(update.uid for update in updates))
        with self._lock:
            state, _ = self._chunks(table)
            changes = {
                (row["uid"], row["chunk_index"]): row
                for row in plan_filter_updates(
                    updates, [row for row in state.rows if row["uid"] in uids]
                )
            }
            if changes:
                state.rows = [
                    {**row, **changes.get((row["uid"], row["chunk_index"]), {})}
                    for row in state.rows
                ]
                state.version += 1
                state.fragments += 1
            return len(changes)

    def scan_document_keys(
        self, table: TableName, site_id: str, *, after_uid: str | None, limit: int
    ) -> KeyPage:
        check_key_limit(limit)
        rows = sorted(
            (
                row
                for row in self._table(table).rows
                if row["site_id"] == site_id
                and (after_uid is None or row["uid"] > after_uid)
            ),
            key=lambda row: row["uid"],
        )
        return KeyPage(
            rows=tuple(row_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    def document_keys(
        self, table: TableName, site_id: str, uids: Sequence[str], *, limit: int
    ) -> KeyPage:
        check_key_limit(limit)
        wanted = set(uids)
        rows = [
            row
            for row in self._table(table).rows
            if row["site_id"] == site_id and row["uid"] in wanted
        ]
        return KeyPage(
            rows=tuple(row_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    def count_live_rows(self, table: TableName, site_id: str) -> int:
        return sum(
            1
            for row in self._table(table).rows
            if row["site_id"] == site_id and not row["is_deleted"]
        )

    def chunk_keys(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> ChunkKeyPage:
        check_key_limit(limit)
        state, _ = self._chunks(table)
        wanted = set(uids)
        rows = sorted(
            (row for row in state.rows if row["uid"] in wanted),
            key=lambda row: (row["uid"], row["chunk_index"]),
        )
        return ChunkKeyPage(
            rows=tuple(chunk_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    def chunk_generations(
        self, table: TableName, uids: Sequence[str]
    ) -> dict[str, str]:
        state, _ = self._chunks(table)
        wanted = set(uids)
        return generations_by_uid(row for row in state.rows if row["uid"] in wanted)

    def chunk_uids_between(
        self,
        table: TableName,
        *,
        after_uid: str | None,
        through_uid: str | None,
        without: Sequence[str],
        limit: int,
    ) -> list[str]:
        state, _ = self._chunks(table)
        known = set(without)
        rows = [
            row
            for row in state.rows
            if (not after_uid or row["uid"] > after_uid)
            and (through_uid is None or row["uid"] <= through_uid)
            and row["uid"] not in known
        ]
        return sorted({str(row["uid"]) for row in rows[:limit]})

    def count_chunks(self, table: TableName) -> int:
        state, _ = self._chunks(table)
        return len(state.rows)

    def vector_index_state(self, table: TableName) -> VectorIndexState | None:
        # The fake has no index: its search compares every row. What a
        # build would report is kept for the status page's tests.
        state, _ = self._chunks(table)
        return state.vector_index

    def build_vector_index(self, table: TableName) -> str:
        self._writable()
        with self._lock:
            state, _ = self._chunks(table)
            if state.vector_index is None and len(state.rows) < vector_index.MIN_ROWS:
                return vector_index.BELOW_THRESHOLD
            made = state.vector_index is None
            state.vector_index = VectorIndexState(
                index_type=vector_index.INDEX_TYPE,
                distance=vector_index.DISTANCE,
                segments=1,
                indexed_rows=len(state.rows),
                unindexed_rows=0,
            )
            return vector_index.CREATED if made else vector_index.RETRAINED

    def search_vector(
        self,
        table: TableName,
        predicate: Predicate,
        query: Sequence[float],
        *,
        limit: int,
        offset: int = 0,
    ) -> VectorPage:
        state, dimension = self._chunks(table)
        require_search_arguments(query, dimension, limit, offset)
        return vector_page(
            (
                (cosine_distance(query, row["vector"]), row)
                for row in state.rows
                if chunk_predicate_matches(predicate, row)
            ),
            limit=limit,
            offset=offset,
        )

    def first_site_id(self, table: TableName) -> str | None:
        rows = self._table(table).rows
        return str(rows[0]["site_id"]) if rows else None

    # -- vector cache ---------------------------------------------------------

    def _cache(self, table: TableName) -> tuple[_Table, int]:
        state = self._table(table)
        if "text_sha256" not in state.schema.names:
            raise SchemaMismatch(f"table {table} is not a cache table")
        return state, int(state.schema.field("vector").type.list_size)

    def ensure_cache_table(
        self, table: TableName, dimension: int, metadata: bytes
    ) -> bool:
        self._writable()
        schema = cache_schema(require_dimension(dimension), metadata)
        with self._lock:
            existing = self._tables.get(table)
            if existing is None:
                self._tables[table] = _Table(schema=schema)
                return True
            if not existing.schema.equals(schema, check_metadata=True):
                raise SchemaMismatch(f"table {table} has other columns or vectors")
            return False

    def cache_dimension(self, table: TableName) -> int | None:
        return cache_width(self._table(table).schema)

    def cache_metadata(self, table: TableName) -> bytes | None:
        value = (self._table(table).schema.metadata or {}).get(CACHE_METADATA_KEY)
        return None if value is None else bytes(value)

    def lookup_cache(
        self, table: TableName, keys: Sequence[str]
    ) -> dict[str, list[float]]:
        wanted = set(require_cache_keys(keys))
        state, _ = self._cache(table)
        return {
            row["text_sha256"]: list(row["vector"])
            for row in state.rows
            if row["text_sha256"] in wanted
        }

    def add_cache_rows(
        self, table: TableName, rows: Sequence[tuple[str, Sequence[float]]]
    ) -> CacheWrite:
        self._writable()
        with self._lock:
            state, dimension = self._cache(table)
            kept, duplicates = distinct_rows(rows, dimension)
            present = {row["text_sha256"] for row in state.rows}
            new = [(key, vector) for key, vector in kept if key not in present]
            if new:
                state.rows.extend(
                    {"text_sha256": key, "vector": vector} for key, vector in new
                )
                state.version += 1
                state.fragments += 1
                state.unindexed += len(new)
        return CacheWrite(
            inserted=len(new), present=len(kept) - len(new), duplicates=duplicates
        )

    def cache_batches(
        self, table: TableName, *, batch_size: int
    ) -> Iterator[list[tuple[str, list[float]]]]:
        if batch_size < 1:
            raise ValueError("batch_size must be 1 or more")
        state, _ = self._cache(table)
        rows = [(row["text_sha256"], list(row["vector"])) for row in state.rows]
        for start in range(0, len(rows), batch_size):
            yield rows[start : start + batch_size]

    # -- versions -------------------------------------------------------------

    def version(self, table: TableName) -> int:
        return self._table(table).version

    def refresh(self, table: TableName) -> int:
        return self._table(table).version

    # -- maintenance ----------------------------------------------------------

    def maintain(
        self,
        table: TableName,
        policy: MaintenancePolicy,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> MaintenanceReport:
        self._writable()
        with self._lock:
            state = self._table(table)
            before = state.version
            unindexed = state.unindexed
            steps: list[StepResult] = []
            interrupted = False
            for name in ("index", "merge", "compact", "cleanup"):
                if interrupted or (
                    should_continue is not None and not should_continue()
                ):
                    interrupted = True
                    steps.append(StepResult(name, False, True, 0.0, None))
                    continue
                ran = name == "cleanup" or (name == "index" and state.unindexed > 0)
                if name == "index" and ran:
                    state.unindexed = 0
                    state.version += 1
                    for index in state.segments:
                        state.segments[index] += 1
                if name == "merge":
                    for index, count in state.segments.items():
                        if count > policy.merge_segments_above:
                            ran = True
                            merged = min(count, policy.merge_segments)
                            state.segments[index] = count - merged + 1
                    if ran:
                        state.version += 1
                if (
                    name == "compact"
                    and state.fragments > policy.compact_fragments_above
                ):
                    ran = True
                    state.fragments = 1
                    state.version += 1
                steps.append(StepResult(name, ran, False, 0.0, None))
            return MaintenanceReport(
                table=table,
                version_before=before,
                version_after=state.version,
                unindexed_before=unindexed,
                unindexed_after=state.unindexed,
                versions_removed=0,
                steps=tuple(steps),
                interrupted=interrupted,
            )

    def close(self) -> None:
        return None

    # -- test setup -----------------------------------------------------------

    def script_matches(
        self,
        table: TableName,
        uids: Sequence[str],
        *,
        reason: str | None = None,
        error: Exception | None = None,
    ) -> None:
        """Set what ``match_uids`` finds in ``table``: these uids in this
        order, or an incomplete result with ``reason``, or ``error``."""
        self._scripts[table] = _Script(tuple(uids), reason, error)

    def _fail_point(self, name: str) -> None:
        if name in self._fail_once:
            self._fail_once.discard(name)
            raise RuntimeError(f"stopped at {name}")

    def _add_raw_row(self, table: TableName, row: Row) -> None:
        """Add a row without the contract (to set up a duplicated uid)."""
        with self._lock:
            state = self._table(table)
            state.rows.append(dict(row))
            state.version += 1

    def _create_foreign_table(self, table: TableName) -> None:
        """Create a table with other columns (to test ``SchemaMismatch``)."""
        with self._lock:
            self._tables[table] = _Table(schema=pa.schema([("other", pa.int64())]))
