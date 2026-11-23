"""The worker: the one thread that writes to LanceDB.

It runs in processes with the role ``writer`` and writes only while it
holds the lease. Each tick handles every site, each step in a ZODB
transaction of its own, so that a conflict undoes that step only:

1. after taking the lease, once per site: the recovery checks;
2. the tick: take the administrator's requests, claim work from the
   outbox, read the objects as they are now, write to LanceDB once,
   complete the work, publish the version, commit (a table to make again
   is made in a tick of its own);
3. the sweep of finished keys, and one range of the reconciliation;
4. the session's own work (``after_commit``): the requests taken in the
   tick, the steps of a rebuild, embedding;
5. maintenance of one table, then publishing its version.

The LanceDB writes are not part of the transactions; when a commit fails,
the outbox is as it was and the next tick writes the same generations
again.

The worker keeps no backend: it asks ``backend_for(root)`` on every tick,
so that the directory it checked before taking the lease is the one it
writes to.

This module imports neither Plone nor lancedb; Plone comes in through the
``SiteSource`` it is given.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import AbstractContextManager
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import Any
from typing import Protocol

import transaction
from ZODB.POSException import ConflictError

from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.compat import CompatReport
from collective.lancedb.compat import check_installed
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import Work
from collective.lancedb.indexing.outbox import merge_build_page
from collective.lancedb.indexing.reconcile import RECONCILE_INTERVAL
from collective.lancedb.indexing.reconcile import RECONCILE_PAGE
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.store import StoreCheck
from collective.lancedb.store import StoreReport

logger = logging.getLogger(__name__)

#: How long a writer whose write the file system refused waits before it
#: tries to become the writer again (seconds).
WRITE_REFUSED_PAUSE = 60.0
#: How long a site's missing table is remembered before the idle tick asks
#: LanceDB again (the table is needed to seed the upkeep schedule).
TABLE_ABSENT_RECHECK = 5.0

Op = DocumentRecord | Tombstone | FilterUpdate
#: Uids read from the catalog at a time, to find the rows it no longer has.
_CATALOG_PAGE = 1000


class WorkerAlreadyRunning(RuntimeError):
    """The process already runs a worker."""


class SiteSkipped(Exception):
    """The site is not this worker's to work on now (its extraction
    contract is newer than this code's): it is left as it is, quietly."""


class BuildUnavailable(RuntimeError):
    """The build cursor cannot be moved (the message is the reason)."""


@dataclass(frozen=True)
class _BuildPage:
    generation: str
    page: list[str]
    #: The cursor reached the end with this page.
    exhausted: bool


@dataclass(frozen=True)
class WorkerSettings:
    batch_limit: int = 50
    poll_interval: float = 1.0
    poll_max_interval: float = 10.0
    lease_ttl: float = 60.0
    #: The longest one LanceDB write is expected to take (seconds).
    write_margin: float = 20.0
    keepalive_max_seconds: float = 1800.0
    #: Reconciliation: catalog uids per range, and seconds
    #: from the end of a pass to the next one.
    reconcile_page: int = RECONCILE_PAGE
    reconcile_interval: float = RECONCILE_INTERVAL
    max_attempts: int = 5
    conflict_backoff_after: int = 3

    def __post_init__(self) -> None:
        # A write must fit in the lease with room to spare, or the lease can
        # expire while the write runs.
        if self.lease_ttl < 3 * self.write_margin:
            raise ValueError("lease_ttl must be at least three write margins")
        if self.batch_limit < 1:
            raise ValueError("batch_limit must be at least 1")


@dataclass(frozen=True)
class AfterCommitResult:
    """What a session's ``after_commit`` did."""

    #: A step was done: the worker goes on without waiting.
    did: bool = False
    #: Rows written per table in this call (the chunks table), for the
    #: maintenance schedule. Counted only once the worker's commit of the
    #: call's transaction went through.
    written: Mapping[TableName, int] = field(default_factory=dict)


class SiteSession(Protocol):
    """One site during one tick."""

    site_id: str
    table: TableName
    outbox: Outbox
    state: WriterState

    def begin_tick(self, now_us: int) -> None:
        """Called once at the start of the site's tick, in the tick's
        transaction, before work is claimed (the place to start a build).
        Sessions opened for other transactions (the sweep, maintenance,
        the checks after taking the lease) never call it."""
        ...

    def build_op(self, work: Work) -> Op: ...

    def build_uids(self, after: str | None, limit: int) -> list[str]:
        """The next uids of the site after ``after``, for the build cursor;
        ``BuildUnavailable`` when they cannot be listed."""
        ...

    def on_table_created(self) -> None: ...

    def after_apply(
        self, backend: LanceBackend, batch: WriteBatch, result: BatchResult
    ) -> Mapping[TableName, int] | None:
        """Right after a successful ``apply``, in the tick's transaction,
        before the work is completed (the place for writes that follow the
        documents, such as the chunks of vector search). It handles its
        own failures; only a ConflictError goes up, and the tick is
        aborted like on any other conflict. Returns the rows it wrote per
        derived table (or None): counted for maintenance once the tick
        committed."""
        ...

    def after_apply_failed(
        self, error: BaseException, batch: WriteBatch, result: BatchResult
    ) -> None:
        """``after_apply`` raised ``error`` (not a ConflictError) for
        ``batch`` and ``result`` (those it was given), and what it wrote was
        undone. In the tick's transaction, before the work is completed:
        record durably what the batch still owes to derived data. Should
        this raise, the tick is aborted: nothing else keeps it."""
        ...

    def on_build_finished(self) -> None: ...

    def on_build_failed(self, reason: str) -> None: ...

    def writes_held(self) -> str | None:
        """Why writes to the site wait (a table switch), or None. A held
        site claims no work and starts no build."""
        ...

    def table_needs_reset(self) -> bool:
        """True until the worker made the active table again from empty."""
        ...

    def on_table_reset(self) -> None:
        """The active table was made again from empty (in the reset tick)."""
        ...

    def previous_table(self) -> TableName | None:
        """The table a rollback would return to, or None. The worker never
        reads, writes or drops it; the reset only checks it is not the
        active table."""
        ...

    def take_requests(self) -> list[str]:
        """Take (and remove) the administrator's requests for the site."""
        ...

    def record_result(self, action: str, *, ok: bool, detail: str) -> None: ...

    def upkeep_settings(self) -> UpkeepSettings:
        """The site's maintenance settings, read on every tick."""
        ...

    def derived_tables(self) -> Sequence[TableName]:
        """The site's tables besides the documents table (the chunks
        table of vector search), maintained like it. Read on every tick;
        a table that does not exist is skipped."""
        ...

    def after_commit(
        self,
        backend: LanceBackend,
        state: WriterState,
        *,
        now: float,
        lease_ok: Callable[[], bool],
        keepalive: Callable[[], AbstractContextManager[lease.KeepAlive]],
        requested: frozenset[str] = frozenset(),
    ) -> AfterCommitResult | bool:
        """After the tick's commit, while the lease is held, inside a
        transaction the worker begins and commits; it neither commits nor
        aborts, and lets a ConflictError through. Runs the ``requested``
        actions taken in the tick and records their results. A bool is
        taken as ``AfterCommitResult(did=...)``."""
        ...


class SiteSource(Protocol):
    def site_ids(self, connection: Any) -> list[str]: ...

    def open(
        self, connection: Any, site_id: str
    ) -> AbstractContextManager[SiteSession]: ...


@dataclass(frozen=True)
class DuplicateScan:
    at: float
    table: TableName
    duplicated: tuple[str, ...]
    truncated: bool
    scanned_rows: int


@dataclass(frozen=True)
class WorkerStatus:
    writer_id: str
    role: str
    running: bool
    holds_lease: bool
    blocked_reason: str | None
    site_blocked: Mapping[str, str]
    store: StoreReport | None
    compat: CompatReport
    last_tick_at: float | None
    last_write_at: float | None
    conflicts: int
    #: Sweeps that gave way to a concurrent edit.
    sweep_conflicts: int
    #: Ranges of the periodic reconciliation that gave way to an edit.
    reconcile_conflicts: int
    slow_writes: int
    rows_written: int
    skipped_stale: int
    skipped_missing: int
    last_error: str | None
    duplicates_repaired: int
    keepalive_exceeded: int
    #: ConflictErrors of after_commit's transaction (apart from the tick's).
    after_commit_conflicts: int
    last_duplicate_scan: DuplicateScan | None


@dataclass
class _Counters:
    conflicts: int = 0
    slow_writes: int = 0
    rows_written: int = 0
    skipped_stale: int = 0
    skipped_missing: int = 0
    duplicates_repaired: int = 0
    keepalive_exceeded: int = 0
    after_commit_conflicts: int = 0
    sweep_conflicts: int = 0
    reconcile_conflicts: int = 0
    last_error: str | None = None
    last_tick_at: float | None = None
    last_write_at: float | None = None
    site_conflicts: dict[str, int] = field(default_factory=dict)
    site_batch: dict[str, int] = field(default_factory=dict)


#: The ``detail`` of a request's result, written in the tick that takes it
#: (the same strings as ``maintenance.requests``, which this module does not
#: import). A result says the request was received, not that it ran.
SCHEDULED = "scheduled"
NOT_IN_THIS_VERSION = "not_in_this_version"
UNKNOWN_ACTION = "unknown_action"
#: Written for a request handed to ``after_commit`` that could not run.
INTERRUPTED = "interrupted"
#: Requests run by the session's ``after_commit``; it records their results.
AFTER_COMMIT_REQUESTS = frozenset({"drop_unused", "vector_rebuild", "vector_index"})
#: Requests a later version runs; this one records them and drops them.
LATER_REQUESTS: frozenset[str] = frozenset()
#: Attempts at writing an ``interrupted`` result when its commit conflicts.
RESULT_ATTEMPTS = 3

#: The ``site_blocked`` reason when the table to reset is the previous one.
RESET_TARGET_IS_PREVIOUS = "reset_target_is_previous"


class _Abort(Exception):
    """Leave the site's transaction without committing (nothing went wrong
    with the work itself)."""


class IndexWorker:
    def __init__(
        self,
        db: Any,
        sites: SiteSource,
        settings: Settings,
        *,
        backend_for: Callable[[Mapping[str, Any]], LanceBackend] | None = None,
        worker_settings: WorkerSettings | None = None,
        clock: Callable[[], float] = time.time,
        upkeep: UpkeepSchedule | None = None,
    ) -> None:
        if backend_for is None:
            from collective.lancedb.backend.shared import get_backend

            backend_for = get_backend
        self.db = db
        self.sites = sites
        self.settings = settings
        self.backend_for = backend_for
        self.worker_settings = worker_settings or WorkerSettings()
        self.clock = clock
        self.upkeep = upkeep or UpkeepSchedule()
        self.writer_id = lease.new_writer_id()
        self._lease: lease.Lease | None = None
        self._acquired: lease.Acquired | None = None
        #: Sites still to check since the lease was taken; None: all of them.
        self._to_recover: set[str] | None = set()
        #: site_id -> table the site must not be written to.
        self._site_blocked: dict[str, tuple[str, TableName]] = {}
        self._duplicate_scan_at: float | None = None
        #: Sites the scan after a takeover has still to look at; None: all.
        self._duplicate_scan_left: set[str] | None = None
        #: Sites whose administrator asked for a duplicate scan.
        self._scan_requested: set[str] = set()
        #: Sites whose administrator asked for maintenance. The table is
        #: chosen when it can run: after a switch, the new active table.
        self._optimize_requested: set[str] = set()
        #: Set when a keepalive given to after_commit was lost or exceeded:
        #: the rest of the tick writes nothing.
        self._halted = False
        #: Set once a table was maintained in this tick: one table per tick.
        self._maintained = False
        #: The tables that are due take that one slot in turn: the
        #: tick of each table's last maintenance (tried,
        #: also when interrupted), and the tables that were due in the
        #: previous tick without getting the slot. A due table leaves the
        #: slot to one of those tried before it, so a table whose
        #: maintenance keeps being interrupted does not keep it.
        self._ticks = 0
        self._tried: dict[TableName, int] = {}
        self._waited: set[TableName] = set()
        self._waiting: set[TableName] = set()
        #: table -> clock time until which it is taken as missing.
        self._table_absent_until: dict[TableName, float] = {}
        self._last_duplicate_scan: DuplicateScan | None = None
        #: Keys to sweep after the commit of the site's tick.
        self._sweep_keys: list[tuple[int, int, str]] = []
        #: Rows after_apply wrote to derived tables in the current site's
        #: tick; counted for maintenance only once the tick committed.
        self._apply_written: list[tuple[TableName, int]] = []
        self._blocked: str | None = None
        self._refused_at: float | None = None
        self._store: StoreReport | None = None
        self._compat = check_installed()
        self._counters = _Counters()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: Set once the loop gave the lease back and ended.
        self.stopped = threading.Event()
        self._tick_lock = threading.Lock()

    # -- the thread -------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise WorkerAlreadyRunning("the worker is already running")
        self._stop.clear()
        self.stopped.clear()
        self._thread = threading.Thread(
            target=self._run, name="collective.lancedb-worker", daemon=True
        )
        self._thread.start()

    def run(self) -> None:
        """Run the loop in this thread until ``request_stop``; the lease is
        given back after the last tick. For scripts; servers use ``start``."""
        self._stop.clear()
        self.stopped.clear()
        self._run()

    def request_stop(self) -> None:
        """Ask the loop to stop after its current tick. Safe in a signal
        handler: it neither touches the database nor takes a lock."""
        self._stop.set()

    def _run(self) -> None:
        try:
            self._loop()
        finally:
            # In the loop's own thread, after its last tick: never in the
            # middle of a transaction of this thread.
            self._release()
            self.stopped.set()

    def _loop(self) -> None:
        wait = self.worker_settings.poll_interval
        while not self._stop.is_set():
            try:
                worked = self.tick()
            except Exception as exc:
                logger.exception("the worker's tick failed")
                self._counters.last_error = type(exc).__name__
                worked = False
            if worked:
                wait = self.worker_settings.poll_interval
                continue
            self._stop.wait(wait)
            wait = min(wait * 2, self.worker_settings.poll_max_interval)

    def stop(self, timeout: float = 30.0) -> None:
        """Ask the loop to stop and wait up to ``timeout`` for it to give the
        lease back. Not from the loop's own thread (use ``request_stop``)."""
        self.request_stop()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                # Still in a tick: releasing from here could meet its
                # commit. The lease expires instead.
                logger.warning("the worker did not stop within %s seconds", timeout)
                return
        self._thread = None
        self._release()  # a worker that ticked without a loop
        self.stopped.set()

    # -- the lease -------------------------------------------------------------------

    def _release(self) -> None:
        if self._lease is not None:
            lease.release(self.db, self.writer_id)
        self._lease = None

    def _may_become_writer(self, now: float) -> bool:
        """The checks before taking the lease; sets ``blocked_reason``."""
        from collective.lancedb.store import check_store
        from collective.lancedb.store import probe_writable

        reason: str | None = None
        if self.settings.role is not Role.WRITER:
            reason = "not_writer"
        elif self._compat.status == "out_of_range":
            reason = "pair_out_of_range"
        elif (
            self._refused_at is not None
            and now - self._refused_at < WRITE_REFUSED_PAUSE
        ):
            reason = "write_refused"
        else:
            report = check_store(self.db, self.settings)
            self._store = report
            if not probe_writable(report.directory):
                reason = "not_writable"
            elif report.check not in (StoreCheck.OK, StoreCheck.UNBOUND_EMPTY):
                reason = report.check.value
        if reason != self._blocked and reason is not None:
            logger.warning("this process does not write to LanceDB: %s", reason)
        self._blocked = reason
        return reason is None

    def _hold_lease(self, now: float) -> bool:
        ttl = self.worker_settings.lease_ttl
        if self._lease is not None and self._lease.until - now > ttl * 2 / 3:
            return True
        if self._lease is None and not self._may_become_writer(now):
            return False
        got = lease.acquire(self.db, self.writer_id, now=now, ttl=ttl)
        if got is None:
            self._lease = None
            return False
        first = self._lease is None
        self._lease = got.lease
        if first:
            # The state of the lease record before this take: none when the
            # previous holder gave it back, expired when it did not.
            logger.info(
                "this process took the writer lease (previous holder: %s)",
                got.previous,
            )
            # Every site is checked before it is written again.
            self._acquired = got
            self._to_recover = None
        if got.previous == "expired":
            # The previous holder may have written what the outbox does not
            # know of: duplicated rows are looked for once its writes are
            # over. Its rows of an older body are used by no search (see
            # ``security.current``).
            self._duplicate_scan_at = now + 2 * ttl
            self._duplicate_scan_left = None
        unbound = (
            self._store is not None and self._store.check is StoreCheck.UNBOUND_EMPTY
        )
        if first and unbound:
            # The first writer of a new store binds the empty directory.
            from collective.lancedb.store import bind_store

            if not bind_store(
                self.db, self.settings, mode="auto", owner=self.writer_id
            ):
                self._release()
                return False
        return True

    def _remaining(self, now: float) -> float:
        return 0.0 if self._lease is None else self._lease.until - now

    # -- the tick ----------------------------------------------------------------

    def tick(self) -> bool:
        """One round over every site; True when work was done."""
        with self._tick_lock:
            now = self.clock()
            self._counters.last_tick_at = now
            if not self._hold_lease(now):
                return False
            worked = False
            self._halted = False
            self._maintained = False
            self._ticks += 1
            self._waited, self._waiting = self._waiting, set()
            manager = transaction.TransactionManager(explicit=True)
            connection = self.db.open(transaction_manager=manager)
            try:
                manager.begin()
                site_ids = self.sites.site_ids(connection)
                manager.abort()
                if self._to_recover is None:
                    self._to_recover = set(site_ids)
                for site_id in site_ids:
                    try:
                        if site_id in self._to_recover and not self._recover(
                            connection, manager, site_id
                        ):
                            continue
                        worked = self._tick_site(connection, manager, site_id) or worked
                    except SiteSkipped:
                        # Seen when the site was opened: nothing was done.
                        if self._in_transaction(manager):
                            manager.abort()
                    except Exception as exc:
                        # One site's failure does not stop the others.
                        logger.exception("the tick of a site failed")
                        self._counters.last_error = type(exc).__name__
                        if self._in_transaction(manager):
                            manager.abort()
                    if self._lease is None or self._halted:
                        break
                if (
                    self._lease is not None
                    and self._duplicate_scan_at is not None
                    and self.clock() >= self._duplicate_scan_at
                ):
                    left = self._duplicate_scan_left
                    todo = [s for s in site_ids if left is None or s in left]
                    unfinished = self._scan_duplicates(connection, manager, todo)
                    if unfinished:
                        # The sites not scanned yet are scanned next tick.
                        self._duplicate_scan_left = set(unfinished)
                    else:
                        self._duplicate_scan_at = None
                        self._duplicate_scan_left = None
                if self._lease is not None and self._scan_requested:
                    # Only the sites of this round: a request for a site left
                    # out waits until it is worked on again.
                    requested = sorted(self._scan_requested & set(site_ids))
                    self._scan_requested.difference_update(requested)
                    unfinished = self._scan_duplicates(connection, manager, requested)
                    self._scan_requested.update(unfinished)
            finally:
                if self._in_transaction(manager):
                    manager.abort()
                connection.close()
            return worked

    def _recover(self, connection: Any, manager: Any, site_id: str) -> bool:
        """The checks after taking the lease, in the site's own transaction;
        the site is written only once they committed."""
        from collective.lancedb.indexing.recovery import on_acquire

        assert self._acquired is not None and self._to_recover is not None
        manager.begin()
        try:
            backend = self.backend_for(connection.root())
            with self.sites.open(connection, site_id) as session:
                report = on_acquire(session, backend, self._acquired, now=self.clock())
                table = session.table
            manager.commit()
        except ConflictError:
            manager.abort()
            self._counters.conflicts += 1
            return False
        except BaseException:
            manager.abort()
            raise
        self._to_recover.discard(site_id)
        if report.table_damaged:
            logger.warning("a site's LanceDB table is missing or damaged")
            self._site_blocked[site_id] = ("table_damaged", table)
        return True

    def _scan_duplicates(
        self,
        connection: Any,
        manager: Any,
        site_ids: list[str],
    ) -> list[str]:
        """Find uids with several rows and write them again (the write
        repairs them): once after taking over an expired lease, and when an
        administrator asks. Returns the sites not scanned (a conflict, or
        the lease was lost), to scan again next tick."""
        unfinished: list[str] = []
        for index, site_id in enumerate(site_ids):
            manager.begin()
            try:
                backend = self.backend_for(connection.root())
                with self.sites.open(connection, site_id) as session:
                    table = session.table
                    if not backend.table_exists(table):
                        manager.abort()
                        continue
                    with self._kept_alive() as keep:
                        report = backend.find_duplicate_uids(table, limit=1000)
                    if not keep.may_continue():
                        # Nothing of this site is committed: it and the
                        # sites after it are scanned again.
                        manager.abort()
                        return unfinished + site_ids[index:]
                    session.outbox.requeue(
                        report.uids, "upsert", now=int(self.clock() * 1e6)
                    )
                manager.commit()
            except ConflictError:
                manager.abort()
                if self._halted:
                    return unfinished + site_ids[index:]
                self._counters.conflicts += 1
                unfinished.append(site_id)
                continue
            except SiteSkipped:
                # The request waits for a worker of the site's contract.
                if self._in_transaction(manager):
                    manager.abort()
                unfinished.append(site_id)
                continue
            except Exception as exc:
                if self._halted:
                    # The keepalive gave up during the read: kept for the
                    # next tick, as a scan stopped there.
                    if self._in_transaction(manager):
                        manager.abort()
                    logger.warning(
                        "the duplicate scan of a site failed after its keepalive"
                        " gave up (%s)",
                        type(exc).__name__,
                    )
                    return unfinished + site_ids[index:]
                # Not retried: a scan that fails would fail every tick.
                logger.exception("the duplicate scan of a site failed")
                self._counters.last_error = type(exc).__name__
                if self._in_transaction(manager):
                    manager.abort()
                continue
            self._last_duplicate_scan = DuplicateScan(
                at=self.clock(),
                table=table,
                duplicated=report.uids,
                truncated=report.truncated,
                scanned_rows=report.scanned_rows,
            )
        return unfinished

    @staticmethod
    def _in_transaction(manager: Any) -> bool:
        try:
            manager.get()
        except Exception:
            return False
        return True

    def _tick_site(self, connection: Any, manager: Any, site_id: str) -> bool:
        """One site's steps 2 to 5 (see the module): the tick's commit comes
        first, and the steps after it run only once it committed. The
        requests are taken in the tick's transaction, so that an action
        that runs long after it is taken once."""
        settings = self.worker_settings
        counters = self._counters
        limit = counters.site_batch.get(site_id, settings.batch_limit)
        manager.begin()
        try:
            backend = self.backend_for(connection.root())
            with self.sites.open(connection, site_id) as session:
                self._sweep_keys = []
                self._apply_written = []
                table = session.table
                # Read again in every tick: nothing of an earlier tick is
                # carried over.
                requested: frozenset[str] = frozenset()
                upkeep_settings = self.upkeep.settings
                derived: Sequence[TableName] = ()
                held = session.writes_held()
                reset = session.table_needs_reset()
                if reset:
                    # The table is made again in a tick of its own, also
                    # while writes are held; its commit comes first.
                    self._reset_table(session, backend)
                    worked, rows = True, 0
                else:
                    blocked = self._site_blocked.get(site_id)
                    if blocked is not None and (
                        blocked[0] == RESET_TARGET_IS_PREVIOUS or blocked[1] == table
                    ):
                        # Nothing is written to a table found damaged, nor
                        # to a site whose table record is wrong.
                        raise _Abort
                    upkeep_settings = session.upkeep_settings()
                    derived = tuple(session.derived_tables())
                    if held is None:
                        session.begin_tick(int(self.clock() * 1_000_000))
                    requested = self._take_requests(session, site_id)
                    if held is None:
                        worked, rows = self._write_site(
                            session, backend, limit, manager
                        )
                    else:
                        # No work and no build start while a switch waits;
                        # the requests, the
                        # commit, the sweep and after_commit still run.
                        worked, rows = False, 0
            manager.commit()
        except _Abort:
            manager.abort()
            return False
        except ConflictError:
            # Edits and the worker meet in the outbox: an ordinary event.
            manager.abort()
            counters.conflicts += 1
            streak = counters.site_conflicts.get(site_id, 0) + 1
            counters.site_conflicts[site_id] = streak
            if streak >= settings.conflict_backoff_after:
                counters.site_batch[site_id] = max(1, limit // 2)
            return False
        except BaseException:
            manager.abort()
            raise
        counters.site_conflicts.pop(site_id, None)
        counters.site_batch.pop(site_id, None)
        if reset:
            # Only now, with the reset committed, may the site be written.
            blocked = self._site_blocked.get(site_id)
            if blocked is not None and blocked[0] == RESET_TARGET_IS_PREVIOUS:
                del self._site_blocked[site_id]
            # No sweep and no upkeep: the reset tick does nothing else.
            return worked
        # The sweep runs in its own short transaction: the tick itself never
        # removes keys of the queue's trees.
        self._sweep(connection, manager, site_id, self._sweep_keys or None)
        if held is None and not self._stop.is_set():
            self._reconcile(connection, manager, site_id, backend)
        # The session's own work after the commit. The
        # requests taken in the tick are handed over from memory; when it
        # cannot run, their results say so.
        written: Mapping[TableName, int] = {}
        if self._lease is not None and not self._stop.is_set():
            result = self._session_after_commit(
                connection, manager, site_id, backend, requested
            )
            worked = result.did or worked
            written = result.written
        elif requested:
            self._record_interrupted(connection, manager, site_id, requested)
        # Also on ticks without work: rows left unindexed by the last edit
        # are maintained once optimize_max_age passes.
        if self._lease is not None and not self._halted and held is None:
            # A held table is not maintained: an optimize asked for meanwhile
            # waits until writing goes on.
            asked = site_id in self._optimize_requested
            if asked:
                self._optimize_requested.discard(site_id)
                self.upkeep.request(table)
            self._after_commit(
                connection, manager, site_id, backend, table, rows, upkeep_settings
            )
            # The other tables written in the tick (by after_apply) and
            # after the commit (the chunks table): after the documents
            # table, one table maintained per tick. Each entry is a write.
            for other, other_rows in [*self._apply_written, *written.items()]:
                # Written now, so it exists, whatever was remembered.
                self._table_absent_until.pop(other, None)
                if self._lease is None or self._halted:
                    break
                self._after_commit(
                    connection,
                    manager,
                    site_id,
                    backend,
                    other,
                    other_rows,
                    upkeep_settings,
                )
            # The site's derived tables are the site's like its documents
            # table, also when nothing was written to them now: they are
            # seeded after a start, and their time trigger and a requested
            # optimize reach them. Only once they exist: a site may have the
            # record of vector search before its first chunk.
            now = self.clock()
            for other in derived:
                if not self._table_exists(backend, other, now):
                    continue
                if asked:
                    self.upkeep.request(other)
                if self._lease is None or self._halted:
                    break
                self._after_commit(
                    connection, manager, site_id, backend, other, 0, upkeep_settings
                )
        return worked

    def _write_site(
        self, session: SiteSession, backend: LanceBackend, limit: int, manager: Any
    ) -> tuple[bool, int]:
        settings = self.worker_settings
        outbox = session.outbox
        now = self.clock()
        now_us = int(now * 1_000_000)
        works = outbox.claim(limit, now=now_us)
        self._sweep_keys = list(outbox.last_scan)
        build = self._take_build_page(session, len(works), limit)
        page_only: list[str] = []
        if build is not None:
            works, page_only = merge_build_page(works, build.page, build.generation)
        if not works and build is None:
            return False, 0
        ops: list[tuple[Work, Op]] = []
        for work in works:
            try:
                ops.append((work, session.build_op(work)))
            except Exception as exc:
                # One document that cannot be read or extracted fails alone.
                outbox.retry(
                    work,
                    now=now_us,
                    error=type(exc).__name__,
                    max_attempts=settings.max_attempts,
                )
        build_ops: list[tuple[str, Op]] = []
        unreadable: list[str] = []
        if build is not None:
            for uid in page_only:
                try:
                    op = session.build_op(Work(uid, "upsert", build.generation, (), 0))
                except Exception:
                    # Not lost: the sweep makes it an ordinary job.
                    unreadable.append(uid)
                    continue
                build_ops.append((uid, op))
        rows = 0
        if ops or build_ops:
            result = self._apply(
                session,
                backend,
                [op for _, op in ops] + [op for _, op in build_ops],
                manager,
            )
            rows = result.rows_written
            for work, _op in ops:
                self._sweep_keys.extend(outbox.keys_of(work))
                outbox.complete(work)
            for uid, _op in build_ops:
                if result.outcomes.get(uid) is not Outcome.SKIPPED_MISSING:
                    outbox.body_written(uid)
        if build is not None:
            outbox.advance_build(
                generation=build.generation,
                cursor=build.page[-1] if build.page else None,
                done=len(build.page),
                failed=unreadable,
            )
            if build.exhausted and not outbox.build_retries_pending():
                # Before the build ends: rows of documents the catalog no
                # longer has are deleted.
                # Counted for maintenance like the rows written above.
                rows += self._delete_missing(
                    session, backend, build.generation, manager
                )
                outbox.finish_build()
                session.on_build_finished()
                blocked = self._site_blocked.get(session.site_id)
                if blocked is not None and blocked[1] != session.table:
                    # A build of a new table replaced the damaged one.
                    self._site_blocked.pop(session.site_id, None)
        return True, rows

    def _session_after_commit(
        self,
        connection: Any,
        manager: Any,
        site_id: str,
        backend: LanceBackend,
        requested: frozenset[str],
    ) -> AfterCommitResult:
        def lease_ok() -> bool:
            if self._halted or self._lease is None:
                # A step of this tick gave the lease up: no later step takes
                # it again before the next tick's checks.
                return False
            try:
                self._check_write_time(self.clock())
            except _Abort:
                return False
            return True

        manager.begin()
        try:
            with self.sites.open(connection, site_id) as session:
                did = session.after_commit(
                    backend,
                    session.state,
                    now=self.clock(),
                    lease_ok=lease_ok,
                    keepalive=self._kept_alive,
                    requested=requested,
                )
            manager.commit()
        except ConflictError:
            # The worker owns this transaction: abort it, and say so for the
            # requests it carried (tables already dropped stay dropped).
            manager.abort()
            self._counters.after_commit_conflicts += 1
            if requested:
                self._record_interrupted(connection, manager, site_id, requested)
            # Its rows are not counted: the next tick writes them again.
            return AfterCommitResult()
        except Exception as exc:
            # A request taken must not vanish without a result: its result
            # is the error's type (never its message), and the error goes on.
            manager.abort()
            if requested:
                self._record_interrupted(
                    connection, manager, site_id, requested, detail=type(exc).__name__
                )
            raise
        except BaseException:
            manager.abort()
            raise
        if isinstance(did, AfterCommitResult):
            return did
        return AfterCommitResult(did=bool(did))

    @contextmanager
    def _kept_alive(self) -> Iterator[lease.KeepAlive]:
        """The lease kept alive for one long step. When the step ends,
        returned or raised, a keepalive that lost the lease or stopped
        extending it stops the tick (``_gave_up``). In a tick that stopped
        already, nothing extends the lease again: the step is given a
        keepalive that says it may not continue."""
        if self._halted or self._lease is None:
            yield lease.KeepAlive.stopped()
            return
        settings = self.worker_settings
        opened: lease.KeepAlive | None = None
        try:
            with lease.lease_keepalive(
                self.db,
                self.writer_id,
                ttl=settings.lease_ttl,
                max_seconds=settings.keepalive_max_seconds,
                clock=self.clock,
            ) as keep:
                opened = keep
                yield keep
        finally:
            if opened is not None:
                self._gave_up(opened)

    def _gave_up(self, keep: lease.KeepAlive) -> bool:
        """After a step kept the lease alive: True when the keepalive lost
        the lease or stopped extending it. Either way this process may not
        hold the lease any more: the tick writes nothing more, and the
        lease is taken again in the next tick, as after a start (every
        site is checked before it is written)."""
        if keep.may_continue():
            return False
        if keep.exceeded:
            self._counters.keepalive_exceeded += 1
        self._lease = None
        self._halted = True
        return True

    def _record_interrupted(
        self,
        connection: Any,
        manager: Any,
        site_id: str,
        requested: frozenset[str],
        *,
        detail: str = INTERRUPTED,
    ) -> None:
        """Results for requests handed over but not run to the end: the
        only write allowed without the lease (a record for the status page;
        neither LanceDB nor the outbox is touched)."""
        for _attempt in range(RESULT_ATTEMPTS):
            manager.begin()
            try:
                with self.sites.open(connection, site_id) as session:
                    for action in sorted(requested):
                        session.record_result(action, ok=False, detail=detail)
                manager.commit()
                return
            except ConflictError:
                manager.abort()
            except BaseException:
                manager.abort()
                raise
        logger.warning("the results of requests not run could not be written")

    def _take_requests(self, session: SiteSession, site_id: str) -> frozenset[str]:
        """The administrator's requests, at the start of a tick that takes
        work (never in a reset tick: taking them removes them). Returns
        those that ``after_commit`` runs; their results are written there."""
        requested: set[str] = set()
        for action in session.take_requests():
            if action in AFTER_COMMIT_REQUESTS:
                requested.add(action)
                continue
            if action == "optimize":
                self._optimize_requested.add(site_id)
            elif action == "scan_duplicates":
                self._scan_requested.add(site_id)
            else:
                # Not run, and not kept: taken again on every tick otherwise.
                detail = (
                    NOT_IN_THIS_VERSION if action in LATER_REQUESTS else UNKNOWN_ACTION
                )
                session.record_result(action, ok=False, detail=detail)
                continue
            session.record_result(action, ok=True, detail=SCHEDULED)
        return frozenset(requested)

    def _reset_table(self, session: SiteSession, backend: LanceBackend) -> None:
        """Make the active table again from empty: drop it, create it, and
        clear the mark. The caller commits; nothing else happens in the
        tick. No row was written to this table yet, so a reset whose commit
        fails can run again."""
        table = session.table
        self._check_write_time(self.clock())
        previous = session.previous_table()
        if previous is not None and previous == table:
            # The table record is wrong: never drop the table a rollback
            # needs. An administrator restarts the build to repair it.
            logger.warning("a site's new table is its previous table: not reset")
            self._site_blocked[session.site_id] = (RESET_TARGET_IS_PREVIOUS, table)
            raise _Abort
        backend.drop_table(table)
        self._ensure_table(backend, table)
        session.on_table_reset()
        session.on_table_created()

    def _ensure_table(self, backend: LanceBackend, table: TableName) -> None:
        """Create the table inside the lease keepalive; _Abort when the
        lease was lost or the keepalive gave up meanwhile."""
        with self._kept_alive() as keep:
            backend.ensure_table(table)
        if not keep.may_continue():
            raise _Abort
        # The lease was extended while the table was created; it is ours
        # only if the record still names this worker.
        current = lease.read(self.db)
        if current is None or current.owner != self.writer_id:
            self._lease = None
            raise _Abort
        self._lease = current

    def _check_write_time(self, now: float) -> None:
        """Enough of the lease is left for one write, or _Abort."""
        settings = self.worker_settings
        if self._remaining(now) < settings.write_margin:
            got = lease.acquire(
                self.db, self.writer_id, now=now, ttl=settings.lease_ttl
            )
            self._lease = None if got is None else got.lease
            if self._remaining(now) < settings.write_margin:
                raise _Abort

    def _delete_missing(
        self,
        session: SiteSession,
        backend: LanceBackend,
        generation: str,
        manager: Any,
    ) -> int:
        """Write a tombstone for each live row whose uid the catalog no
        longer has; returns the rows written, which count for maintenance.

        A whole build writes the documents of the catalog only. A row of a
        document deleted while the table was not active (a rollback takes
        an older table back) would stay live, with the text it had, until
        the table is built again from empty. Read once per build: the uids
        and generations of the live rows, and the catalog's uids. The
        tombstones carry the build's generation: a row written after the
        build started is newer and stays. They are written in
        batches of ``batch_limit``, as the worker's other writes: after a
        rollback they can be thousands, and each write is checked against
        the lease's margin on its own. The tick counts its rows as one
        write for maintenance, while each batch adds a fragment: with many
        rows, maintenance by rows written comes first.
        """
        table = session.table
        if not backend.table_exists(table):
            return 0
        live = {uid for uid, _ in backend.row_keys(table, session.site_id)}
        if not live:
            return 0
        known: set[str] = set()
        after: str | None = None
        while True:
            page = session.build_uids(after, _CATALOG_PAGE)
            known.update(page)
            if len(page) < _CATALOG_PAGE:
                break
            after = page[-1]
        missing = sorted(live - known)
        written = 0
        size = self.worker_settings.batch_limit
        for start in range(0, len(missing), size):
            result = self._apply(
                session,
                backend,
                [
                    Tombstone(session.site_id, uid, generation)
                    for uid in missing[start : start + size]
                ],
                manager,
            )
            written += result.rows_written
        return written

    def _take_build_page(
        self, session: SiteSession, taken: int, limit: int
    ) -> _BuildPage | None:
        """The next page of the build cursor, when room is left in the tick
        and the build's generation is known."""
        outbox = session.outbox
        progress = outbox.build_progress()
        if progress is None or progress.error is not None or taken >= limit:
            return None
        generation = outbox.build_generation()
        if generation is None:
            # Started in this transaction: the cursor moves from the next tick.
            return None
        wanted = limit - taken
        try:
            page = session.build_uids(outbox.build_cursor(), wanted)
        except BuildUnavailable as exc:
            reason = str(exc) or "build_unavailable"
            outbox.fail_build(reason)
            session.on_build_failed(reason)
            return None
        return _BuildPage(generation, list(page), exhausted=len(page) < wanted)

    def _apply(
        self, session: SiteSession, backend: LanceBackend, ops: list[Op], manager: Any
    ) -> Any:
        settings = self.worker_settings
        table = session.table
        if not backend.table_exists(table):
            self._ensure_table(backend, table)
        # Every tick that writes says so: an aborted tick takes the mark back
        # while the table it made stays, and a mark made again (the add-on
        # installed again) is set again. The mark writes nothing when set.
        session.on_table_created()
        # Checked right before the write: a check made before a long step
        # does not cover the write after it.
        now = self.clock()
        self._check_write_time(now)
        batch = WriteBatch(
            upserts=tuple(op for op in ops if isinstance(op, DocumentRecord)),
            deletes=tuple(op for op in ops if isinstance(op, Tombstone)),
            filter_updates=tuple(op for op in ops if isinstance(op, FilterUpdate)),
            indexed_at=datetime.fromtimestamp(now, tz=UTC),
        )
        started = time.monotonic()
        try:
            result = backend.apply(table, batch)
        except Exception as exc:
            self._write_failed(exc)
            raise _Abort from exc
        if time.monotonic() - started > settings.write_margin:
            self._counters.slow_writes += 1
            logger.warning("a LanceDB write took longer than the write margin")
        counters = self._counters
        counters.rows_written += result.rows_written
        counters.duplicates_repaired += len(result.repaired_duplicates)
        outcomes = list(result.outcomes.values())
        counters.skipped_stale += outcomes.count(Outcome.SKIPPED_STALE)
        counters.skipped_missing += outcomes.count(Outcome.SKIPPED_MISSING)
        if result.rows_written:
            session.state.publish(table, result.version, now=now)
            counters.last_write_at = now
        self._after_apply(session, backend, batch, result, manager)
        return result

    def _after_apply(
        self,
        session: SiteSession,
        backend: LanceBackend,
        batch: WriteBatch,
        result: BatchResult,
        manager: Any,
    ) -> None:
        # The hook may write to LanceDB too, after a write that may have
        # used up the lease: checked again. Too little left aborts the tick
        # rather than committing without the hook, which records what
        # still has to follow the documents; the next tick writes the same
        # generations again and calls it then.
        self._check_write_time(self.clock())
        savepoint = manager.savepoint()
        try:
            derived = session.after_apply(backend, batch, result)
        except ConflictError:
            raise
        except Exception as exc:
            # A bug in the hook: the keyword writes go on. What
            # it wrote before failing is undone, not committed half-done,
            # and the session is told, to have its derived data checked
            # again later.
            savepoint.rollback()
            logger.exception("the site's after_apply failed")
            self._counters.last_error = type(exc).__name__
            try:
                session.after_apply_failed(exc, batch, result)
            except ConflictError:
                raise
            except Exception as again:
                # Nothing recorded what the batch owes: the work must not be
                # completed. The next tick writes it again;
                # a failure that stays stops the site's keyword writes too,
                # which last_error and the log show.
                logger.exception("the site's after_apply_failed failed")
                self._counters.last_error = type(again).__name__
                raise _Abort from again
            return
        for table, rows in (derived or {}).items():
            if rows > 0:
                self._apply_written.append((table, rows))

    def _sweep(
        self,
        connection: Any,
        manager: Any,
        site_id: str,
        keys: list[tuple[int, int, str]] | None,
    ) -> None:
        """Remove finished keys: those of this tick, or a step of the round."""
        if self._lease is None:
            return
        manager.begin()
        try:
            with self.sites.open(connection, site_id) as session:
                session.outbox.sweep(limit=500, keys=keys)
                # Build uids that could not be read become ordinary jobs, in
                # this same short transaction.
                session.outbox.flush_build_retries(now=int(self.clock() * 1e6))
            manager.commit()
        except ConflictError:
            # The sweep gives way to edits; the keys stay until a later one.
            manager.abort()
            self._counters.sweep_conflicts += 1
        except BaseException:
            manager.abort()
            raise

    def _reconcile(
        self, connection: Any, manager: Any, site_id: str, backend: LanceBackend
    ) -> None:
        """One range of the reconciliation, in a short transaction of its
        own: the work it queues and the cursor's move commit together."""
        if self._lease is None:
            return
        settings = self.worker_settings
        manager.begin()
        try:
            with self.sites.open(connection, site_id) as session:
                # Only sessions that keep body versions reconcile.
                step = getattr(session, "reconcile", None)
                if step is None:
                    manager.abort()
                    return
                step(
                    backend,
                    now=self.clock(),
                    page=settings.reconcile_page,
                    interval=settings.reconcile_interval,
                )
            manager.commit()
        except ConflictError:
            # Gives way to edits: the same range is read again next time.
            manager.abort()
            self._counters.reconcile_conflicts += 1
        except SiteSkipped:
            manager.abort()
            raise
        except Exception as exc:
            # Logged, and the tick goes on: the site's other work after the
            # commit (requests, vector, upkeep) does not depend on it.
            manager.abort()
            self._counters.last_error = type(exc).__name__
            logger.warning("the reconciliation of %s failed (%s)", site_id, exc)
        except BaseException:
            manager.abort()
            raise

    def _write_failed(self, exc: BaseException) -> None:
        from collective.lancedb.store import is_write_refused

        self._counters.last_error = type(exc).__name__
        if is_write_refused(exc):
            # The directory cannot be written here: give the lease back so
            # that a process that can write takes over.
            self._refused_at = self.clock()
            self._blocked = "write_refused"
            self._release()

    def _after_commit(
        self,
        connection: Any,
        manager: Any,
        site_id: str,
        backend: LanceBackend,
        table: TableName,
        rows: int,
        upkeep: UpkeepSettings,
    ) -> None:
        now = self.clock()
        if not self.upkeep.seeded(table) and self._table_exists(backend, table, now):
            self.upkeep.seed(
                table,
                backend.unindexed_rows(table),
                now=now,
                fragments=backend.fragment_count(table),
            )
        else:
            self.upkeep.note_written(table, rows, now=now)
        if not self.upkeep.due(table, now=now, settings=upkeep):
            self._waited.discard(table)
            return
        if self._lease is not None and not self._maintained and not self._yields(table):
            # One table per tick: writing is not held back for long.
            self._maintained = True
            self._tried[table] = self._ticks
            self._waited.discard(table)
            self._maintain(connection, manager, site_id, backend, table, upkeep)
        else:
            self._waiting.add(table)

    def _yields(self, table: TableName) -> bool:
        """Whether a table that waited in the previous tick was maintained
        less recently than ``table`` (never, at the oldest): it gets the
        slot first. A waiting table that is no longer due when its turn
        comes leaves the slot unused for that one tick at the most."""
        mine = self._tried.get(table, -1)
        return any(
            self._tried.get(other, -1) < mine
            for other in self._waited
            if other != table
        )

    def _table_exists(
        self, backend: LanceBackend, table: TableName, now: float
    ) -> bool:
        """Whether the table exists, remembering a missing one for a few
        seconds so that idle ticks do not ask LanceDB every time. A table
        the worker creates meanwhile is counted by note_written."""
        if self._table_absent_until.get(table, -1.0) > now:
            return False
        if backend.table_exists(table):
            self._table_absent_until.pop(table, None)
            return True
        self._table_absent_until[table] = now + TABLE_ABSENT_RECHECK
        return False

    def _maintain(
        self,
        connection: Any,
        manager: Any,
        site_id: str,
        backend: LanceBackend,
        table: TableName,
        upkeep: UpkeepSettings,
    ) -> None:
        with self._kept_alive() as keep:
            # Compact whenever more than one fragment is left, not only above
            # the default threshold: what maintenance leaves, the next writes
            # add to, and each write's cost and memory grow with the
            # fragments.
            policy = MaintenancePolicy(
                retention_seconds=upkeep.retention_seconds,
                compact_fragments_above=1,
            )
            report = backend.maintain(
                table,
                policy,
                # A stop request also ends maintenance between steps.
                should_continue=lambda: keep.may_continue() and not self._stop.is_set(),
            )
        if not keep.may_continue():
            # Neither marked done nor published: the table stays due, and
            # the next maintenance, under the lease, publishes its version.
            return
        if not report.interrupted:
            self.upkeep.done(table, report, now=self.clock())
        manager.begin()
        try:
            with self.sites.open(connection, site_id) as session:
                # The published version is the documents table's, which
                # readers follow; other tables are read by interval only.
                if table == session.table:
                    session.state.publish(table, report.version_after, now=self.clock())
            manager.commit()
        except ConflictError:
            manager.abort()
            self._counters.conflicts += 1

    # -- status ---------------------------------------------------------------------

    def status(self) -> WorkerStatus:
        counters = self._counters
        return WorkerStatus(
            writer_id=self.writer_id,
            role=self.settings.role.value,
            running=self._thread is not None and self._thread.is_alive(),
            holds_lease=self._lease is not None,
            blocked_reason=self._blocked,
            site_blocked={
                site: reason for site, (reason, _) in self._site_blocked.items()
            },
            last_duplicate_scan=self._last_duplicate_scan,
            store=self._store,
            compat=self._compat,
            last_tick_at=counters.last_tick_at,
            last_write_at=counters.last_write_at,
            conflicts=counters.conflicts,
            sweep_conflicts=counters.sweep_conflicts,
            reconcile_conflicts=counters.reconcile_conflicts,
            slow_writes=counters.slow_writes,
            rows_written=counters.rows_written,
            skipped_stale=counters.skipped_stale,
            skipped_missing=counters.skipped_missing,
            last_error=counters.last_error,
            duplicates_repaired=counters.duplicates_repaired,
            keepalive_exceeded=counters.keepalive_exceeded,
            after_commit_conflicts=counters.after_commit_conflicts,
        )
