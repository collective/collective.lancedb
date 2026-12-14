"""The real backend: an embedded LanceDB directory.

One connection per directory and one cached handle per table, shared by
every thread of the process. Writes are serialized by one lock; reads use
the cached handles without it.

A cached handle stays at the version it opened until it is refreshed.
Every write refreshes it first: otherwise rows written by another process
are invisible, the generation comparison does not see them and the write
adds a second row for the uid.
"""

from __future__ import annotations

import contextlib
import random
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any
from typing import TypeVar

import pyarrow as pa
from ZODB.POSException import ConflictError

from collective.lancedb.backend import vector_index
from collective.lancedb.backend.cache import LOOKUP_SLICE
from collective.lancedb.backend.cache import cache_width
from collective.lancedb.backend.cache import distinct_rows
from collective.lancedb.backend.cache import require_cache_keys
from collective.lancedb.backend.chunks import CHUNK_HIT_COLUMNS
from collective.lancedb.backend.chunks import CHUNK_KEY
from collective.lancedb.backend.chunks import CHUNK_STATE_COLUMNS
from collective.lancedb.backend.chunks import DISTANCE
from collective.lancedb.backend.chunks import DOCUMENT_STATE_COLUMNS
from collective.lancedb.backend.chunks import ChunkPlan
from collective.lancedb.backend.chunks import generations_by_uid
from collective.lancedb.backend.chunks import plan_chunk_sets
from collective.lancedb.backend.chunks import plan_filter_updates
from collective.lancedb.backend.chunks import require_dimension
from collective.lancedb.backend.chunks import require_distinct_uids
from collective.lancedb.backend.chunks import require_search_arguments
from collective.lancedb.backend.chunks import vector_page
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.errors import WriteStopped
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.interfaces import TableShape
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import compile_chunk_predicate
from collective.lancedb.backend.predicate import compile_predicate
from collective.lancedb.backend.predicate import older_copies_clause
from collective.lancedb.backend.predicate import quote_literal
from collective.lancedb.backend.predicate import timestamp_literal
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
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import RowState
from collective.lancedb.backend.records import UidPage
from collective.lancedb.backend.records import VectorPage
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.records import validate_batch
from collective.lancedb.backend.rows import CHUNK_KEY_COLUMNS
from collective.lancedb.backend.rows import ROW_KEY_COLUMNS
from collective.lancedb.backend.rows import SOURCE_COLUMNS
from collective.lancedb.backend.rows import STATE_ONLY_COLUMNS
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
from collective.lancedb.backend.schema import CACHE_INDEX_PLAN
from collective.lancedb.backend.schema import CACHE_METADATA_KEY
from collective.lancedb.backend.schema import CHUNK_KEY_FIELD
from collective.lancedb.backend.schema import CHUNKS_INDEX_PLAN
from collective.lancedb.backend.schema import DATE_COLUMN_NAMES
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import IndexSpec
from collective.lancedb.backend.schema import cache_schema
from collective.lancedb.backend.schema import chunk_table_shape
from collective.lancedb.backend.schema import chunks_schema
from collective.lancedb.backend.schema import document_table_shape
from collective.lancedb.backend.schema import missing_fields
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.text.fulltext import enumerate_full_text

_T = TypeVar("_T")

#: The merge updates a stored row only with a generation at least as new:
#: a writer that planned from older rows (one that lost the lease and went
#: on) cannot put back an older version over a newer writer's row. Lance
#: checks it against the rows of the version it commits to, also when it
#: retries a merge after a concurrent commit.
NOT_OLDER = "target.generation <= source.generation"

#: The capacities of the connection's caches, passed
#: explicitly. lancedb's default session allows far larger caches (6 GiB of
#: index details and 1 GiB of metadata in 0.41), which a writer that keeps
#: writing one row at a time grows towards, and maintenance does not give
#: back. In a run on synthetic tables (lancedb 0.41, 800 single writes) a
#: writer grew from about 1.1 to 2.3 GiB with the defaults, and stayed near
#: 1.5 GiB with 64 MiB each over the same run (docs/compat/writer-memory.md).
#: On a synthetic site of 100,000 documents, 64 MiB of index details was
#: full and made warm vector search about 12% slower at p95 than the
#: defaults; with 256 MiB the session held what the defaults held (80 MB)
#: and no search was slower (docs/compat/search-cache.md). A writer of
#: 6,000 documents never filled 64 MiB and held the same with 64 and
#: 256 MiB; by the rule set before that run the decision was to keep
#: 64 MiB (docs/compat/writer-cache.md). In each process, the cache may
#: hold at most 192 MiB more: a limit on what the cache counts, not on the
#: process's memory, which was not measured with a full cache.
INDEX_CACHE_BYTES = 256 * 2**20
METADATA_CACHE_BYTES = 64 * 2**20

#: Commit conflicts that lance reports as retryable (several processes
#: creating the same table or index) are retried this many times.
_RETRIES = 12
_RETRY_WAIT = 0.02
_RETRY_MAX_WAIT = 0.5

#: Parts of the messages lance uses when a file of the open version is gone
#: (removed by a cleanup in another process, or a stale NFS handle); lance
#: has no exception type for it. On a local disk lance says "Not found: "
#: followed by the file's path (``RuntimeError: lance error: Not found:
#: /...`` or ``... Generic N/A error: Not found: /...``); a bare "not found"
#: would also match a missing table or column.
_VANISHED_MARKERS = (
    "not found: /",
    "no such file or directory",
    "os error 2)",
    "stale file handle",
    "os error 116)",
)


_STATE_COLUMNS = ["uid", "generation", "is_deleted", "indexed_at"]
_TEXT_COLUMNS = [
    "uid",
    "site_id",
    "generation",
    "is_deleted",
    "indexed_at",
    "title",
    "description",
    "body",
    "body_version",
    "body_contract",
]


class _Stopped(RuntimeError):
    """Raised by a test hook between two commits of a write."""


def is_file_vanished(exc: BaseException) -> bool:
    """Whether ``exc`` says a file of the open table version is gone."""
    message = str(exc).lower()
    return isinstance(exc, OSError | RuntimeError) and any(
        marker in message for marker in _VANISHED_MARKERS
    )


def _with_commit_retry(
    attempt: Callable[[], _T], *, after_conflict: Callable[[], object] | None = None
) -> _T:
    # Only RuntimeError carries lance's commit conflicts; a ValueError is a
    # mistake in the request and waiting does not fix it.
    last: RuntimeError | None = None
    for number in range(_RETRIES):
        try:
            return attempt()
        except RuntimeError as exc:
            last = exc
            wait = min(_RETRY_WAIT * 2**number, _RETRY_MAX_WAIT)
            time.sleep(wait * (0.5 + random.random()))
            if after_conflict is not None:
                after_conflict()
    assert last is not None
    raise last


def _has_index(handle: Any, spec: IndexSpec) -> bool:
    return any(
        spec.column in (config.columns or []) for config in handle.list_indices()
    )


def _create_index_unless_there(handle: Any, spec: IndexSpec) -> None:
    # Checked on every attempt: another process may have created the index
    # while this one waited.
    if not _has_index(handle, spec):
        handle.create_index(spec.column, config=_index_config(spec))


def _index_config(spec: IndexSpec) -> Any:
    from lancedb.index import FTS
    from lancedb.index import BTree
    from lancedb.index import LabelList

    if spec.kind == "BTREE":
        return BTree()
    if spec.kind == "LABEL_LIST":
        return LabelList()
    if spec.kind == "FTS":
        options: dict[str, Any] = dict(spec.options)
        return FTS(**options)
    raise ValueError(f"unknown index kind {spec.kind}")


def _shape(schema: pa.Schema) -> list[tuple[str, pa.DataType]]:
    return [(field.name, field.type) for field in schema]


_chunk_table_shape = chunk_table_shape


def _stored_metadata(schema: pa.Schema) -> bytes | None:
    metadata = schema.metadata or {}
    value = metadata.get(CACHE_METADATA_KEY)
    return None if value is None else bytes(value)


def _with_dates(columns: list[str], handle: Any) -> list[str]:
    """``columns`` and the dates the table of ``handle`` has: a table made
    before them is read without them (as no date). Only the dates may be
    missing; every other column is asked for."""
    names = set(handle.schema.names)
    return [*columns, *(name for name in DATE_COLUMN_NAMES if name in names)]


def _uid_clause(uids: Sequence[str]) -> str:
    return f"uid IN ({', '.join(quote_literal(uid) for uid in uids)})"


def _not_newer_clause(
    uids: Sequence[str], bounds: Mapping[str, str], *, unbounded: Sequence[str] = ()
) -> str:
    """The chunks of ``uids`` that are not newer than the generation of
    their set (``bounds``); every chunk of the ``unbounded`` ones, whose
    document is gone."""
    parts = [
        f"uid = {quote_literal(uid)}"
        if uid in unbounded
        else f"(uid = {quote_literal(uid)}"
        f" AND generation <= {quote_literal(bounds[uid])})"
        for uid in uids
    ]
    return " OR ".join(parts)


class EmbeddedBackend:
    """``LanceBackend`` on a local LanceDB directory."""

    def __init__(self, uri: Path) -> None:
        self._uri = Path(uri)
        self._connection: Any = None
        #: The connection's session, with the cache limits.
        self._session: Any = None
        #: Read handles: each stays at the version it opened; ``refresh``
        #: swaps in a handle at the latest version.
        self._handles: dict[TableName, Any] = {}
        #: Write handles: moved to the latest version before each write.
        self._writers: dict[TableName, Any] = {}
        #: Opening the connection and the handle caches.
        self._open_lock = threading.Lock()
        #: Every write of this process, one at a time.
        self._write_lock = threading.RLock()
        #: Test hook: names of points where the next write stops once.
        self._fail_once: set[str] = set()

    def _fail_point(self, name: str) -> None:
        if name in self._fail_once:
            self._fail_once.discard(name)
            raise _Stopped(f"stopped at {name}")

    @property
    def read_only(self) -> bool:
        return False

    @property
    def uri(self) -> Path:
        return self._uri

    # -- connection and handles -----------------------------------------------

    def _connect(self) -> Any:
        with self._open_lock:
            if self._connection is None:
                # Only ensure_table creates the directory: a process that
                # never writes (a reader, a writer without the lease) must
                # not create an empty directory of its own at a wrong path.
                if not self._uri.is_dir():
                    raise BackendUnavailable("the LanceDB directory does not exist")
                try:
                    import lancedb

                    session = lancedb.Session(
                        index_cache_size_bytes=INDEX_CACHE_BYTES,
                        metadata_cache_size_bytes=METADATA_CACHE_BYTES,
                    )
                    self._connection = lancedb.connect(str(self._uri), session=session)
                    self._session = session
                except Exception as exc:
                    raise BackendUnavailable(
                        f"cannot open the LanceDB directory ({type(exc).__name__})"
                    ) from exc
            return self._connection

    @property
    def session(self) -> Any:
        """The connection's ``lancedb.Session`` (its caches are bounded);
        None before the connection opens."""
        return self._session

    def _open(self, table: TableName) -> Any:
        connection = self._connect()
        try:
            return connection.open_table(table)
        except ValueError as exc:
            # lance says "Table '...' was not found" with a ValueError.
            raise TableMissing(f"table {table} does not exist") from exc
        except Exception as exc:
            raise BackendError(
                f"cannot open table {table} ({type(exc).__name__})"
            ) from exc

    def _handle(self, table: TableName) -> Any:
        with self._open_lock:
            handle = self._handles.get(table)
        if handle is not None:
            return handle
        opened = self._open(table)
        with self._open_lock:
            return self._handles.setdefault(table, opened)

    def _writer(self, table: TableName) -> Any:
        """The write handle, at the latest version. Call with the write lock."""
        handle = self._writers.get(table)
        if handle is None:
            handle = self._writers[table] = self._open(table)
        handle.checkout_latest()
        return handle

    def _swap(self, table: TableName) -> Any:
        """Open a read handle at the latest version and swap it in. Reads
        that already took the old handle finish on it."""
        opened = self._open(table)
        with self._open_lock:
            self._handles[table] = opened
        return opened

    def _forget(self, table: TableName) -> None:
        with self._open_lock:
            self._handles.pop(table, None)
            self._writers.pop(table, None)

    def _read(self, table: TableName, read: Callable[[Any], _T]) -> _T:
        """Run ``read`` on the read handle taken once, so that one call reads
        one version; retry once on a swapped-in handle if the files of the
        open version vanished."""
        handle = self._handle(table)
        try:
            return read(handle)
        except (BackendError, ConflictError):
            # A conflict of the ZODB read inside (the current versions of a
            # search) is the transaction's to retry, not a backend error.
            raise
        except Exception as exc:
            if not is_file_vanished(exc):
                raise BackendError(
                    f"read of {table} failed ({type(exc).__name__})"
                ) from exc
        try:
            return read(self._swap(table))
        except ConflictError:
            raise
        except Exception as exc:
            raise BackendReadError(
                f"read of {table} failed after a refresh ({type(exc).__name__})"
            ) from exc

    @staticmethod
    def _rows(handle: Any, where: str, columns: list[str] | None = None) -> list[Row]:
        query = handle.search().where(where)
        if columns is not None:
            query = query.select(columns)
        rows: list[Row] = query.limit(None).to_list()
        return rows

    # -- tables ---------------------------------------------------------------

    def table_exists(self, table: TableName) -> bool:
        # Called on every search: an open handle answers without I/O.
        with self._open_lock:
            if table in self._handles:
                return True
        try:
            self._open(table)
        except TableMissing:
            self._forget(table)
            return False
        return True

    def ensure_table(self, table: TableName) -> None:
        schema = table_schema()
        with self._write_lock:
            try:
                self._uri.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BackendUnavailable(
                    f"cannot create the LanceDB directory ({type(exc).__name__})"
                ) from exc
            connection = self._connect()
            try:
                self._open(table)
                created = False
            except TableMissing:
                created = True
            if created:
                # Only a missing table is created: a table of the older shape
                # is taken as it is (the writer gives it the dates).
                try:
                    _with_commit_retry(
                        lambda: connection.create_table(
                            table, schema=schema, exist_ok=True
                        )
                    )
                except ValueError as exc:
                    # create_table refuses an existing table with another
                    # schema.
                    raise SchemaMismatch(f"table {table} has other columns") from exc
                except Exception as exc:
                    raise BackendError(
                        f"cannot create table {table} ({type(exc).__name__})"
                    ) from exc
            handle = self._writer(table)
            if document_table_shape(handle.schema) == "other":
                raise SchemaMismatch(f"table {table} has other columns")
            for spec in INDEX_PLAN:
                self._ensure_index(handle, spec)
            self._swap(table)

    @staticmethod
    def _ensure_index(handle: Any, spec: IndexSpec) -> None:
        try:
            _with_commit_retry(
                partial(_create_index_unless_there, handle, spec),
                after_conflict=handle.checkout_latest,
            )
        except RuntimeError as exc:
            if not _has_index(handle, spec):
                raise BackendError(
                    f"cannot create the index on {spec.column} ({type(exc).__name__})"
                ) from exc

    def list_tables(self) -> list[TableName]:
        connection = self._connect()
        names: list[str] = []
        token: str | None = None
        while True:
            listing = connection.list_tables(page_token=token)
            names.extend(listing.tables)
            token = listing.page_token
            if not token:
                break
        return sorted(TableName(name) for name in set(names))

    def drop_table(self, table: TableName) -> None:
        with self._write_lock:
            self._forget(table)
            try:
                self._connect().drop_table(table, ignore_missing=True)
            except Exception as exc:
                raise BackendError(
                    f"cannot drop table {table} ({type(exc).__name__})"
                ) from exc

    # -- writes ---------------------------------------------------------------

    def apply(self, table: TableName, batch: WriteBatch) -> BatchResult:
        validate_batch(batch)
        with self._write_lock:
            try:
                handle = self._writer(table)
                uids = [item.uid for item in batch.items()]
                current: dict[str, list[Row]] = {}
                if uids:
                    for row in self._rows(handle, _uid_clause(uids)):
                        current.setdefault(row["uid"], []).append(row)
                plan = plan_batch(batch, current)
                # The plan was made from the rows read above. Another writer
                # (a process that lost the lease, or took it) may store a
                # newer generation before this write lands: the stores below
                # leave such a row alone, and the items it overtook end as
                # skipped.
                check: set[str] = set()
                if plan.repaired:
                    schema = table_schema()
                    handle.add(pa.Table.from_pylist(plan.repaired, schema=schema))
                    self._fail_point("repair_delete")
                    handle.delete(
                        older_copies_clause(plan.cutoffs, plan.repaired_generations)
                    )
                    self._fail_point("after_repair_delete")
                    check.update(plan.repair)
                if plan.rows:
                    data = pa.Table.from_pylist(plan.rows, schema=table_schema())
                    merged = (
                        handle.merge_insert("uid")
                        # "<=", not "<": a tick that aborted after its write
                        # writes the same generation again, and must succeed.
                        .when_matched_update_all(where=NOT_OLDER)
                        .when_not_matched_insert_all()
                        .execute(data)
                    )
                    stored = merged.num_updated_rows + merged.num_inserted_rows
                    if stored < len(plan.rows):
                        check.update(str(row["uid"]) for row in plan.rows)
                outcomes = dict(plan.outcomes)
                if check:
                    handle.checkout_latest()
                    overtaken = self._overtaken(handle, plan, check)
                    for uid in overtaken:
                        outcomes[uid] = Outcome.SKIPPED_STALE
                version = int(handle.version)
                if plan.repaired or plan.rows:
                    self._swap(table)
            except (BackendError, _Stopped):
                raise
            except Exception as exc:
                raise BackendError(
                    f"write to {table} failed ({type(exc).__name__})"
                ) from exc
        skipped = sum(
            1
            for uid, outcome in outcomes.items()
            if outcome is Outcome.SKIPPED_STALE
            and plan.outcomes[uid] is Outcome.WRITTEN
        )
        return BatchResult(
            outcomes=outcomes,
            version=version,
            rows_written=plan.rows_written - skipped,
            repaired_duplicates=plan.repair,
        )

    def _overtaken(self, handle: Any, plan: Any, uids: set[str]) -> set[str]:
        """The uids of ``plan`` whose stored newest generation is newer than
        the one this write carries: another writer stored it meanwhile.
        A repaired row added beside such a row is deleted again, so that
        no older copy is left to match."""
        planned = {str(row["uid"]): str(row["generation"]) for row in plan.rows}
        planned.update(plan.repaired_generations)
        stored: dict[str, str] = {}
        for row in self._rows(handle, _uid_clause(sorted(uids)), ["uid", "generation"]):
            uid = str(row["uid"])
            stored[uid] = max(stored.get(uid, ""), str(row["generation"]))
        overtaken = {
            uid for uid in uids if uid in planned and stored.get(uid, "") > planned[uid]
        }
        added = [row for row in plan.repaired if str(row["uid"]) in overtaken]
        if added:
            handle.delete(
                " OR ".join(
                    f"(uid = {quote_literal(str(row['uid']))}"
                    f" AND generation = {quote_literal(str(row['generation']))}"
                    f" AND indexed_at = {timestamp_literal(row['indexed_at'])})"
                    for row in added
                )
            )
        return overtaken

    def delete_rows(self, table: TableName, uids: Sequence[str]) -> int:
        if not uids:
            return 0
        with self._write_lock:
            try:
                result = self._writer(table).delete(_uid_clause(uids))
                self._swap(table)
            except BackendError:
                raise
            except Exception as exc:
                raise BackendError(
                    f"delete in {table} failed ({type(exc).__name__})"
                ) from exc
        return int(result.num_deleted_rows)

    # -- reads ----------------------------------------------------------------

    def list_uids(
        self, table: TableName, predicate: Predicate, *, limit: int
    ) -> UidPage:
        where = compile_predicate(predicate)
        rows = self._read(table, lambda handle: self._rows(handle, where, ["uid"]))
        uids = sorted({row["uid"] for row in rows})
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
        if not isinstance(node, Term | Phrase | Not | All | AnyOf):
            raise ValueError("node must be a text query")
        from collective.lancedb.backend.fts import LanceFullTextSource

        # One handle for the whole enumeration: every call reads one version.
        # A retry after vanished files starts over and drops what was found.
        return self._read(
            table,
            lambda handle: enumerate_full_text(
                node,
                source=LanceFullTextSource(handle, predicate, current),
                deadline=deadline,
                with_scores=with_scores,
            ),
        )

    def row_states(self, table: TableName, uids: Sequence[str]) -> dict[str, RowState]:
        if not uids:
            self._handle(table)
            return {}
        where = _uid_clause(uids)
        rows = self._read(
            table, lambda handle: self._rows(handle, where, _STATE_COLUMNS)
        )
        found: dict[str, list[Row]] = {}
        for row in rows:
            found.setdefault(row["uid"], []).append(row)
        return {uid: row_state(group) for uid, group in found.items()}

    def count_rows(self, table: TableName) -> int:
        return self._read(table, lambda handle: int(handle.count_rows()))

    def unindexed_rows(self, table: TableName) -> int:
        return self._read(table, self._unindexed_count)

    @staticmethod
    def _unindexed_count(handle: Any) -> int:
        return max(
            (
                int(handle.index_stats(config.name).num_unindexed_rows)
                for config in handle.list_indices()
            ),
            default=0,
        )

    def index_segments(self, table: TableName) -> dict[str, int]:
        return self._read(table, partial(self._segment_counts, table=table))

    @staticmethod
    def _segment_counts(handle: Any, *, table: TableName) -> dict[str, int]:
        counts: dict[str, int] = {}
        for config in handle.list_indices():
            stats = handle.index_stats(config.name)
            if stats is None:
                raise BackendReadError(
                    f"index {config.name} of {table} has no statistics"
                )
            counts[str(config.name)] = int(stats.num_indices)
        return counts

    def fragment_count(self, table: TableName) -> int:
        # The table's own statistics: a read, allowed to readers too.
        return self._read(
            table,
            lambda handle: int(handle.stats()["fragment_stats"]["num_fragments"]),
        )

    def find_duplicate_uids(self, table: TableName, *, limit: int) -> DuplicateReport:
        uids = self._read(table, self._every_uid)
        counts: dict[str, int] = {}
        for uid in uids:
            counts[uid] = counts.get(uid, 0) + 1
        duplicated = sorted(uid for uid, count in counts.items() if count > 1)
        return DuplicateReport(
            uids=tuple(duplicated[:limit]),
            truncated=len(duplicated) > limit,
            scanned_rows=len(uids),
        )

    @staticmethod
    def _every_uid(handle: Any) -> list[str]:
        column = handle.search().select(["uid"]).limit(None).to_arrow()["uid"]
        return [str(uid) for uid in column.to_pylist()]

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
        columns = list(SOURCE_COLUMNS if with_body else STATE_ONLY_COLUMNS)
        where = f"site_id = {quote_literal(site_id)}"
        if after_uid is not None:
            where += f" AND uid > {quote_literal(after_uid)}"
        if uids is not None:
            if not uids:
                self._handle(table)
                return []
            where += f" AND {_uid_clause(uids)}"

        if uids is not None and after_uid is None:
            return self._read(
                table,
                lambda handle: self._newest_records(
                    handle,
                    site_id,
                    sorted(set(uids)),
                    limit,
                    _with_dates(columns, handle),
                    with_body,
                ),
            )

        return self._read(
            table,
            partial(
                self._chosen_records,
                site_id=site_id,
                where=where,
                columns=columns,
                after_uid=after_uid,
                uids=uids,
                limit=limit,
                with_body=with_body,
            ),
        )

    def _chosen_records(
        self,
        handle: Any,
        *,
        site_id: str,
        where: str,
        columns: list[str],
        after_uid: str | None,
        uids: Sequence[str] | None,
        limit: int,
        with_body: bool,
    ) -> list[DocumentRecord]:
        # The small columns first, to choose the uids; the text only for
        # those. Both reads use one handle, so one version.
        wanted = _with_dates(columns, handle)
        live = live_newest(self._rows(handle, where, _STATE_COLUMNS))
        chosen = selected_uids(live, after_uid=after_uid, uids=uids)[:limit]
        if not chosen:
            return []
        rows = self._rows(
            handle,
            f"site_id = {quote_literal(site_id)} AND {_uid_clause(chosen)}",
            wanted,
        )
        found = live_newest(rows)
        return [
            document_record(found[uid], with_body=with_body)
            for uid in chosen
            if uid in found
        ]

    @staticmethod
    def _newest_records(
        handle: Any,
        site_id: str,
        uids: list[str],
        limit: int,
        columns: list[str],
        with_body: bool,
    ) -> list[DocumentRecord]:
        """The newest row of each of ``uids``, chosen by LanceDB: one row of
        a uid comes out, however many copies it has (a newest tombstone
        means no record)."""
        from lancedb.query import ColumnOrdering

        newest_first = [
            ColumnOrdering(column_name="generation", ascending=False),
            ColumnOrdering(column_name="indexed_at", ascending=False),
        ]
        found: list[DocumentRecord] = []
        for uid in uids:
            if len(found) == limit:
                break
            where = f"site_id = {quote_literal(site_id)} AND uid = {quote_literal(uid)}"
            rows: list[Row] = (
                handle.search()
                .where(where)
                .select(sorted({*columns, "is_deleted"}))
                .order_by(newest_first)
                .limit(1)
                .to_list()
            )
            if rows and not rows[0]["is_deleted"]:
                found.append(document_record(rows[0], with_body=with_body))
        return found

    def row_keys(self, table: TableName, site_id: str) -> list[tuple[str, str]]:
        where = f"site_id = {quote_literal(site_id)}"
        rows = self._read(
            table, lambda handle: self._rows(handle, where, _STATE_COLUMNS)
        )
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
        where = compile_predicate(predicate)
        rows = self._read(
            table, lambda handle: self._rows(handle, where, _TEXT_COLUMNS)
        )
        matching: dict[str, list[Row]] = {}
        for row in rows:
            # Each row is checked before the newest of a uid is chosen: an
            # older body never stands in for the current one (see ``security.current``).
            if current.accepts(row["uid"], row["body_version"], row["body_contract"]):
                matching.setdefault(row["uid"], []).append(row)
        return {
            uid: document_text(newest(group), body_limit)
            for uid, group in matching.items()
        }

    # -- chunks ---------------------------------------------------------------

    @staticmethod
    def _dimension(handle: Any, table: TableName) -> int:
        schema = handle.schema
        if "vector" not in schema.names:
            raise SchemaMismatch(f"table {table} is not a chunks table")
        return int(schema.field("vector").type.list_size)

    def ensure_chunks_table(self, table: TableName, dimension: int) -> bool:
        schema = chunks_schema(require_dimension(dimension))
        with self._write_lock:
            try:
                self._uri.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BackendUnavailable(
                    f"cannot create the LanceDB directory ({type(exc).__name__})"
                ) from exc
            connection = self._connect()
            try:
                self._open(table)
                created = False
            except TableMissing:
                created = True
            if created:
                # Only a missing table is created: a table of the older shape
                # is taken as it is (it gets the key column on its own).
                try:
                    _with_commit_retry(
                        lambda: connection.create_table(
                            table, schema=schema, exist_ok=True
                        )
                    )
                except ValueError as exc:
                    raise SchemaMismatch(f"table {table} has other columns") from exc
                except Exception as exc:
                    raise BackendError(
                        f"cannot create table {table} ({type(exc).__name__})"
                    ) from exc
            handle = self._writer(table)
            if _chunk_table_shape(handle.schema, dimension) == "other":
                raise SchemaMismatch(f"table {table} has other columns")
            for spec in CHUNKS_INDEX_PLAN:
                self._ensure_index(handle, spec)
            self._swap(table)
        return created

    def reset_chunks_table(self, table: TableName, dimension: int) -> None:
        schema = chunks_schema(require_dimension(dimension))
        with self._write_lock:
            # Only a chunks table is overwritten, never another table that
            # was named by mistake.
            with contextlib.suppress(TableMissing):
                self._dimension(self._writer(table), table)
            try:
                self._uri.mkdir(parents=True, exist_ok=True)
                connection = self._connect()
                # Overwritten in place: a new version of the same table, which
                # handles that are open reach with a refresh. Dropping it
                # first would leave them reading the dropped table.
                _with_commit_retry(
                    lambda: connection.create_table(
                        table, schema=schema, mode="overwrite"
                    )
                )
            except BackendError:
                raise
            except Exception as exc:
                raise BackendError(
                    f"cannot reset table {table} ({type(exc).__name__})"
                ) from exc
            # The write handle was opened on the table before the overwrite.
            self._writers.pop(table, None)
            handle = self._writer(table)
            for spec in CHUNKS_INDEX_PLAN:
                self._ensure_index(handle, spec)
            self._swap(table)

    def _document_states(
        self, documents: TableName, uids: Sequence[str]
    ) -> dict[str, list[Row]]:
        """The documents rows of ``uids`` as they are now, by uid."""
        current: dict[str, list[Row]] = {}
        if uids:
            rows = self._rows(
                self._writer(documents), _uid_clause(uids), DOCUMENT_STATE_COLUMNS
            )
            for row in rows:
                current.setdefault(row["uid"], []).append(row)
        return current

    def replace_chunk_sets(
        self, table: TableName, documents: TableName, items: Sequence[ChunkSet]
    ) -> ChunkSetsResult:
        require_distinct_uids(item.uid for item in items)
        with self._write_lock:
            handle = self._writer(table)
            dimension = self._dimension(handle, table)
            plan = self._chunk_plan(documents, items, dimension)
            written = removed = 0
            stale, missing = plan.skipped_stale, plan.skipped_missing
            try:
                if plan.replaced:
                    bounds = {item.uid: item.generation for item in items}
                    removed += self._merge_chunks(handle, plan, bounds)
                    kept = [
                        item
                        for item in items
                        if item.uid in plan.replaced and item.uid not in missing
                    ]
                    # The documents rows are what counts, and they are read
                    # once more, now that the rows are in the table. A set
                    # whose document was written or removed meanwhile lost
                    # (another writer took over, and this one has not
                    # noticed yet): its rows are taken out again.
                    kept, late, gone = self._drop_overtaken(
                        handle, documents, kept, bounds, dimension
                    )
                    # Then the chunks are compared with the sets. Where a
                    # document does not have exactly the chunks of its set,
                    # its chunks go and its set is written once more, once:
                    #
                    # - chunks newer than the row, taken as left from a
                    #   table that was taken back. (The row is that of the
                    #   table this call was given. A writer still holding a
                    #   table that was replaced since looks the same from
                    #   here; nothing in this call tells them apart.)
                    # - the same chunk twice, left by two writers that
                    #   inserted the same set at once.
                    amiss, surplus = self._chunks_amiss(handle, kept, bounds)
                    if amiss:
                        removed += surplus
                        handle.delete(_uid_clause(amiss))
                        again = [item for item in kept if item.uid in amiss]
                        removed += self._merge_chunks(
                            handle,
                            self._chunk_plan(documents, again, dimension),
                            bounds,
                        )
                        kept, later, lost = self._drop_overtaken(
                            handle, documents, kept, bounds, dimension
                        )
                        late, gone = late + later, gone + lost
                    stale, missing = stale + late, missing + gone
                    written = self._require_stored(handle, table, kept, bounds)
                    self._swap(table)
                version = int(handle.version)
            except BackendError:
                raise
            except Exception as exc:
                raise BackendError(
                    f"write to {table} failed ({type(exc).__name__})"
                ) from exc
        return ChunkSetsResult(
            rows_removed=removed,
            rows_written=written,
            version=version,
            skipped_stale=stale,
            skipped_missing=missing,
        )

    def _chunk_plan(
        self, documents: TableName, items: Sequence[ChunkSet], dimension: int
    ) -> ChunkPlan:
        """``plan_chunk_sets`` against the documents rows as they are now."""
        return plan_chunk_sets(
            items,
            self._document_states(documents, [item.uid for item in items]),
            dimension,
        )

    def _drop_overtaken(
        self,
        handle: Any,
        documents: TableName,
        items: list[ChunkSet],
        bounds: Mapping[str, str],
        dimension: int,
    ) -> tuple[list[ChunkSet], tuple[str, ...], tuple[str, ...]]:
        """Take out the rows of the sets whose document row is no longer of
        their generation: the sets that are left, the uids whose document
        was written again, and those whose document is gone."""
        check = self._chunk_plan(documents, items, dimension)
        lost = check.skipped_stale + check.skipped_missing
        if lost:
            handle.delete(_not_newer_clause(lost, bounds))
        return (
            [item for item in items if item.uid not in lost],
            check.skipped_stale,
            check.skipped_missing,
        )

    def _merge_chunks(
        self, handle: Any, plan: ChunkPlan, bounds: Mapping[str, str]
    ) -> int:
        """Write a plan in one merge; the rows it removed.

        Rows with the same key are replaced, new ones added, and the other
        rows of the same documents removed. A delete followed by an add
        would leave a document without chunks if the add never happened.

        Rows of a newer generation are neither replaced nor removed:
        another writer may have written them since the plan was made.
        """
        if not plan.replaced:
            return 0
        data = pa.Table.from_pylist(plan.rows, schema=handle.schema)
        merged = (
            handle.merge_insert(CHUNK_KEY)
            .when_matched_update_all(where=NOT_OLDER)
            .when_not_matched_insert_all()
            .when_not_matched_by_source_delete(
                _not_newer_clause(plan.replaced, bounds, unbounded=plan.skipped_missing)
            )
            .execute(data)
        )
        return int(merged.num_deleted_rows)

    def _chunk_generations_of(
        self, handle: Any, uids: Sequence[str]
    ) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {uid: [] for uid in uids}
        if uids:
            for row in self._rows(handle, _uid_clause(uids), ["uid", "generation"]):
                found[str(row["uid"])].append(str(row["generation"]))
        return found

    def _chunks_amiss(
        self, handle: Any, items: list[ChunkSet], bounds: Mapping[str, str]
    ) -> tuple[list[str], int]:
        """The uids of ``items`` whose chunks in the table are not exactly
        those of their set, and how many rows writing those sets anew will
        have removed (the rows there now that are not rows of the set)."""
        generations = self._chunk_generations_of(handle, [item.uid for item in items])
        amiss: list[str] = []
        surplus = 0
        for item in items:
            found, wanted = generations[item.uid], bounds[item.uid]
            if found != [wanted] * len(item.rows):
                amiss.append(item.uid)
                surplus += len(found) - min(found.count(wanted), len(item.rows))
        return amiss, surplus

    def _require_stored(
        self,
        handle: Any,
        table: TableName,
        items: list[ChunkSet],
        bounds: Mapping[str, str],
    ) -> int:
        """The rows of ``items`` as the table has them now; an error unless
        each document has exactly the chunks of its set. A write that the
        table did not take is never counted as done."""
        if self._chunks_amiss(handle, items, bounds)[0]:
            raise BackendError(f"write to {table} was not taken for every row")
        return sum(len(item.rows) for item in items)

    def delete_chunks(self, table: TableName, uids: Sequence[str]) -> int:
        with self._write_lock:
            self._dimension(self._writer(table), table)
            return self.delete_rows(table, uids)

    def update_chunk_filters(
        self, table: TableName, updates: Sequence[FilterUpdate]
    ) -> int:
        uids = require_distinct_uids(update.uid for update in updates)
        with self._write_lock:
            handle = self._writer(table)
            self._dimension(handle, table)
            if not uids:
                return 0
            updated = 0
            try:
                rows = plan_filter_updates(
                    updates,
                    self._rows(handle, _uid_clause(uids), CHUNK_STATE_COLUMNS),
                )
                if rows:
                    # Only the key, the generation and the filter columns go
                    # in: the vectors are not part of the write.
                    names = list(rows[0])
                    partial = pa.schema([handle.schema.field(name) for name in names])
                    data = pa.Table.from_pylist(rows, schema=partial)
                    # Chunks that another writer made of a newer generation
                    # since the rows were read keep their filters.
                    merged = (
                        handle.merge_insert(CHUNK_KEY)
                        .when_matched_update_all(where=NOT_OLDER)
                        .execute(data)
                    )
                    updated = int(merged.num_updated_rows)
                    self._swap(table)
            except BackendError:
                raise
            except Exception as exc:
                raise BackendError(
                    f"write to {table} failed ({type(exc).__name__})"
                ) from exc
        return updated

    def scan_document_keys(
        self, table: TableName, site_id: str, *, after_uid: str | None, limit: int
    ) -> KeyPage:
        check_key_limit(limit)
        where = f"site_id = {quote_literal(site_id)}"
        if after_uid is not None:
            where += f" AND uid > {quote_literal(after_uid)}"

        rows = self._read(
            table, partial(self._key_rows_by_uid, where=where, limit=limit)
        )
        return KeyPage(
            rows=tuple(row_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    @staticmethod
    def _key_rows_by_uid(handle: Any, *, where: str, limit: int) -> list[Row]:
        from lancedb.query import ColumnOrdering

        # Ordered and stopped by LanceDB: one row more than the limit says
        # whether there are more.
        rows: list[Row] = (
            handle.search()
            .where(where)
            .select(ROW_KEY_COLUMNS)
            .order_by([ColumnOrdering(column_name="uid")])
            .limit(limit + 1)
            .to_list()
        )
        return rows

    def document_keys(
        self, table: TableName, site_id: str, uids: Sequence[str], *, limit: int
    ) -> KeyPage:
        check_key_limit(limit)
        if not uids:
            self._handle(table)
            return KeyPage(rows=(), cut=False)
        where = f"site_id = {quote_literal(site_id)} AND {_uid_clause(uids)}"

        rows = self._read(table, partial(self._key_rows, where=where, limit=limit))
        return KeyPage(
            rows=tuple(row_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    @staticmethod
    def _key_rows(handle: Any, *, where: str, limit: int) -> list[Row]:
        rows: list[Row] = (
            handle.search()
            .where(where)
            .select(ROW_KEY_COLUMNS)
            .limit(limit + 1)
            .to_list()
        )
        return rows

    def count_live_rows(self, table: TableName, site_id: str) -> int:
        where = f"site_id = {quote_literal(site_id)} AND is_deleted = false"
        return int(self._read(table, lambda handle: handle.count_rows(where)))

    def chunk_table_shape(self, table: TableName, dimension: int) -> TableShape:
        require_dimension(dimension)
        try:
            # The latest version: another process may have changed it.
            handle = self._open(table)
        except TableMissing:
            return "missing"
        return _chunk_table_shape(handle.schema, dimension)

    def add_chunk_columns(
        self,
        table: TableName,
        dimension: int,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        require_dimension(dimension)
        with self._write_lock:
            try:
                _with_commit_retry(
                    partial(
                        self._add_chunk_columns_once, table, dimension, may_continue
                    )
                )
            except (BackendError, ConflictError):
                raise
            except Exception as exc:
                raise BackendError(
                    f"cannot add the key column to {table} ({type(exc).__name__})"
                ) from exc
            self._swap(table)
            return _chunk_table_shape(self._writer(table).schema, dimension)

    def _add_chunk_columns_once(
        self,
        table: TableName,
        dimension: int,
        may_continue: Callable[[], bool] | None,
    ) -> None:
        # Before each try: the wait after a conflict may have cost the writer
        # its lease.
        if may_continue is not None and not may_continue():
            raise WriteStopped(f"the column of {table} was not added")
        # Looked at again before each try: a conflict may have been another
        # writer adding the same column.
        handle = self._writer(table)
        if _chunk_table_shape(handle.schema, dimension) == "older":
            handle.add_columns(missing_fields(handle.schema, chunks_schema(dimension)))

    def document_table_shape(self, table: TableName) -> TableShape:
        try:
            # The latest version: another process may have changed it.
            handle = self._open(table)
        except TableMissing:
            return "missing"
        return document_table_shape(handle.schema)

    def add_document_columns(
        self,
        table: TableName,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        with self._write_lock:
            try:
                _with_commit_retry(
                    partial(self._add_document_columns_once, table, may_continue)
                )
            except (BackendError, ConflictError):
                raise
            except Exception as exc:
                raise BackendError(
                    f"cannot add the dates to {table} ({type(exc).__name__})"
                ) from exc
            self._swap(table)
            return document_table_shape(self._writer(table).schema)

    def _add_document_columns_once(
        self, table: TableName, may_continue: Callable[[], bool] | None
    ) -> None:
        # Before each try: the wait after a conflict may have cost the writer
        # its lease.
        if may_continue is not None and not may_continue():
            raise WriteStopped(f"the dates of {table} were not added")
        handle = self._writer(table)
        if document_table_shape(handle.schema) == "older":
            handle.add_columns(missing_fields(handle.schema, table_schema()))

    def chunk_vectors(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> dict[str, dict[str, list[float]]]:
        check_key_limit(limit)
        if not uids:
            return {}
        name = CHUNK_KEY_FIELD.name
        where = f"{_uid_clause(uids)} AND {name} IS NOT NULL"

        found: dict[str, dict[str, list[float]]] = {}
        rows = self._read(
            table, partial(self._keyed_vector_rows, where=where, limit=limit)
        )
        for row in rows:
            found.setdefault(str(row["uid"]), {})[str(row[name])] = list(row["vector"])
        return found

    @staticmethod
    def _keyed_vector_rows(handle: Any, *, where: str, limit: int) -> list[Row]:
        name = CHUNK_KEY_FIELD.name
        if name not in handle.schema.names:
            return []
        rows: list[Row] = (
            handle.search()
            .where(where)
            .select(["uid", name, "vector"])
            .limit(limit)
            .to_list()
        )
        return rows

    def chunk_keys(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> ChunkKeyPage:
        check_key_limit(limit)
        self._dimension(self._handle(table), table)
        if not uids:
            return ChunkKeyPage(rows=(), cut=False)
        where = _uid_clause(uids)

        rows = self._read(
            table, partial(self._chunk_key_rows, where=where, limit=limit)
        )
        return ChunkKeyPage(
            rows=tuple(chunk_key(row) for row in rows[:limit]), cut=len(rows) > limit
        )

    @staticmethod
    def _chunk_key_rows(handle: Any, *, where: str, limit: int) -> list[Row]:
        from lancedb.query import ColumnOrdering

        rows: list[Row] = (
            handle.search()
            .where(where)
            .select(CHUNK_KEY_COLUMNS)
            .order_by(
                [
                    ColumnOrdering(column_name="uid"),
                    ColumnOrdering(column_name="chunk_index"),
                ]
            )
            .limit(limit + 1)
            .to_list()
        )
        return rows

    def chunk_generations(
        self, table: TableName, uids: Sequence[str]
    ) -> dict[str, str]:
        self._dimension(self._handle(table), table)
        if not uids:
            return {}
        where = _uid_clause(uids)
        return generations_by_uid(
            self._read(
                table, lambda handle: self._rows(handle, where, ["uid", "generation"])
            )
        )

    def chunk_uids_between(
        self,
        table: TableName,
        *,
        after_uid: str | None,
        through_uid: str | None,
        without: Sequence[str],
        limit: int,
    ) -> list[str]:
        self._dimension(self._handle(table), table)
        clauses = [f"uid > {quote_literal(after_uid or '')}"]
        if through_uid is not None:
            clauses.append(f"uid <= {quote_literal(through_uid)}")
        if without:
            clauses.append(f"NOT ({_uid_clause(without)})")
        where = " AND ".join(clauses)

        rows = self._read(table, partial(self._uid_rows, where=where, limit=limit))
        return sorted({str(row["uid"]) for row in rows})

    @staticmethod
    def _uid_rows(handle: Any, *, where: str, limit: int) -> list[Row]:
        rows: list[Row] = (
            handle.search().where(where).select(["uid"]).limit(limit).to_list()
        )
        return rows

    def vector_index_state(
        self, table: TableName
    ) -> vector_index.VectorIndexState | None:
        return self._read(table, vector_index.vector_index_state)

    def build_vector_index(self, table: TableName) -> str:
        with self._write_lock:
            handle = self._writer(table)
            try:
                return vector_index.build_vector_index(handle)
            finally:
                # Searches of this process use the index from now on.
                self._swap(table)

    def count_chunks(self, table: TableName) -> int:
        self._dimension(self._handle(table), table)
        return self.count_rows(table)

    def search_vector(
        self,
        table: TableName,
        predicate: Predicate,
        query: Sequence[float],
        *,
        limit: int,
        offset: int = 0,
    ) -> VectorPage:
        dimension = self._dimension(self._handle(table), table)
        require_search_arguments(query, dimension, limit, offset)
        vector = [float(value) for value in query]
        route, scored = self._read(
            table,
            partial(
                self._scored_hits,
                table=table,
                predicate=predicate,
                vector=vector,
                limit=limit,
                offset=offset,
            ),
        )
        if route is vector_index.Route.INDEX:
            return vector_index.index_page(scored, limit=limit, offset=offset)
        return vector_page(scored, limit=limit, offset=offset)

    @staticmethod
    def _scored_hits(
        handle: Any,
        *,
        table: TableName,
        predicate: Predicate,
        vector: list[float],
        limit: int,
        offset: int,
    ) -> tuple[vector_index.Route, list[tuple[float, Row]]]:
        # The ranges are chosen by the columns of the handle the rows come
        # from: a table made before the dates drops their ranges.
        where = compile_chunk_predicate(predicate, columns=handle.schema.names)
        # The route is read from the handle the rows come from: a handle
        # taken again after its files vanished decides it again.
        route = vector_index.vector_route(handle, table)
        # One more than the page, to say whether there is more. The rows are
        # ordered here: lance orders by distance alone, and rows at the same
        # distance must come in the same order every time.
        wanted = vector_index.wanted_rows(route, limit=limit, offset=offset)
        builder = (
            handle.search(vector).distance_type(DISTANCE).where(where, prefilter=True)
        )
        rows: list[Row] = (
            vector_index.apply_route(builder, route)
            .select([*CHUNK_HIT_COLUMNS, "_distance"])
            .limit(wanted)
            .to_list()
        )
        scored = []
        for row in rows:
            distance = row.get("_distance")
            if distance is None:
                # Never answered as distance 0, the best there is.
                raise BackendError(f"search of {table} returned no distance")
            scored.append((float(distance), row))
        return route, scored

    def first_site_id(self, table: TableName) -> str | None:
        return self._read(table, self._site_id_of_a_row)

    @staticmethod
    def _site_id_of_a_row(handle: Any) -> str | None:
        rows = handle.search().select(["site_id"]).limit(1).to_list()
        return str(rows[0]["site_id"]) if rows else None

    # -- vector cache ---------------------------------------------------------

    def ensure_cache_table(
        self, table: TableName, dimension: int, metadata: bytes
    ) -> bool:
        schema = cache_schema(require_dimension(dimension), metadata)
        with self._write_lock:
            try:
                self._uri.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BackendUnavailable(
                    f"cannot create the LanceDB directory ({type(exc).__name__})"
                ) from exc
            connection = self._connect()
            try:
                self._open(table)
                created = False
            except TableMissing:
                created = True
            try:
                _with_commit_retry(
                    lambda: connection.create_table(table, schema=schema, exist_ok=True)
                )
            except ValueError as exc:
                raise SchemaMismatch(f"table {table} has other columns") from exc
            except Exception as exc:
                raise BackendError(
                    f"cannot create table {table} ({type(exc).__name__})"
                ) from exc
            handle = self._writer(table)
            if (
                _shape(handle.schema) != _shape(schema)
                or _stored_metadata(handle.schema) != metadata
            ):
                raise SchemaMismatch(f"table {table} has other columns or vectors")
            for spec in CACHE_INDEX_PLAN:
                self._ensure_index(handle, spec)
            self._swap(table)
        return created

    def cache_metadata(self, table: TableName) -> bytes | None:
        return self._read(table, lambda handle: _stored_metadata(handle.schema))

    def cache_dimension(self, table: TableName) -> int | None:
        return self._read(table, lambda handle: cache_width(handle.schema))

    def lookup_cache(
        self, table: TableName, keys: Sequence[str]
    ) -> dict[str, list[float]]:
        wanted = sorted(set(require_cache_keys(keys)))
        if not wanted:
            return {}
        return self._read(table, partial(self._cached_vectors, wanted=wanted))

    def _cached_vectors(
        self, handle: Any, *, wanted: list[str]
    ) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        for start in range(0, len(wanted), LOOKUP_SLICE):
            part = wanted[start : start + LOOKUP_SLICE]
            clause = f"text_sha256 IN ({', '.join(quote_literal(key) for key in part)})"
            for row in self._rows(handle, clause, ["text_sha256", "vector"]):
                found.setdefault(str(row["text_sha256"]), list(row["vector"]))
        return found

    def add_cache_rows(
        self, table: TableName, rows: Sequence[tuple[str, Sequence[float]]]
    ) -> CacheWrite:
        with self._write_lock:
            handle = self._writer(table)
            dimension = self._dimension(handle, table)
            kept, duplicates = distinct_rows(rows, dimension)
            if not kept:
                return CacheWrite(inserted=0, present=0, duplicates=duplicates)
            data = pa.Table.from_arrays(
                [
                    pa.array([key for key, _ in kept], pa.string()),
                    pa.FixedSizeListArray.from_arrays(
                        pa.array(
                            [value for _, vector in kept for value in vector],
                            pa.float32(),
                        ),
                        dimension,
                    ),
                ],
                schema=handle.schema,
            )
            try:
                merged = (
                    handle.merge_insert("text_sha256")
                    .when_not_matched_insert_all()
                    .execute(data)
                )
            except Exception as exc:
                raise BackendError(
                    f"write to {table} failed ({type(exc).__name__})"
                ) from exc
            inserted = int(merged.num_inserted_rows)
            self._swap(table)
        return CacheWrite(
            inserted=inserted, present=len(kept) - inserted, duplicates=duplicates
        )

    def cache_batches(
        self, table: TableName, *, batch_size: int
    ) -> Iterator[list[tuple[str, list[float]]]]:
        if batch_size < 1:
            raise ValueError("batch_size must be 1 or more")
        handle = self._handle(table)
        try:
            reader = (
                handle.search()
                .select(["text_sha256", "vector"])
                .limit(None)
                .to_batches(batch_size)
            )
            for batch in reader:
                keys = batch.column("text_sha256").to_pylist()
                vectors = batch.column("vector").to_pylist()
                yield list(zip(keys, vectors, strict=True))
        except (BackendError, ConflictError):
            raise
        except Exception as exc:
            raise BackendError(
                f"read of {table} failed ({type(exc).__name__})"
            ) from exc

    # -- versions -------------------------------------------------------------

    def version(self, table: TableName) -> int:
        return int(self._handle(table).version)

    def refresh(self, table: TableName) -> int:
        return int(self._swap(table).version)

    # -- maintenance ----------------------------------------------------------

    def maintain(
        self,
        table: TableName,
        policy: MaintenancePolicy,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> MaintenanceReport:
        from collective.lancedb.backend.maintenance import maintain_table

        with self._write_lock:
            handle = self._writer(table)
            try:
                return maintain_table(
                    handle, table, policy, should_continue=should_continue
                )
            finally:
                # The steps run through another handle (a pylance dataset);
                # without a swap the read handle keeps reading the version
                # before them.
                self._swap(table)

    def close(self) -> None:
        with self._open_lock:
            self._handles.clear()
            self._writers.clear()
            self._connection = None
            self._session = None
