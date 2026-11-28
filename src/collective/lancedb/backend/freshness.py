"""When a reader takes in the versions the writer made.

A read handle stays at its version until it is swapped (spec of the
shared backend). Before a search, ``ensure_fresh`` decides from the
version the writer published in the ZODB whether to swap: always when the
store's epoch changed, after ``refresh_interval`` in any case, and when
the published version is ahead of the open one (at most every
``refresh_min_interval``).

A reader that cannot see the published version yet is ``catching_up``
during ``stale_grace`` and ``stale`` after it. The grace is counted from
when the reader first learned of the version it has not reached (its
target), so a writer that keeps publishing does not extend it.

This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Literal

from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.indexing.state import PublishedVersion

State = Literal["current", "catching_up", "stale"]


@dataclass(frozen=True)
class FreshnessSettings:
    #: Swap at least this often (seconds).
    refresh_interval: float = 30.0
    #: While a published version is not visible yet, swap at most this often.
    refresh_min_interval: float = 1.0
    #: Seconds after a version was written during which not seeing it is a
    #: normal delay.
    stale_grace: float = 120.0


@dataclass(frozen=True)
class Freshness:
    table: TableName
    #: The version this process has open.
    opened: int
    #: The store epoch last seen.
    epoch: int | None
    #: The version the ZODB knows of, if any.
    published: int | None
    state: State
    #: When the reader learned of the version it has not reached.
    behind_since: float | None
    lag_seconds: float | None
    last_refresh_at: float | None


@dataclass
class _TableState:
    lock: threading.Lock
    last_refresh_at: float | None = None
    epoch: int | None = None
    #: (version, written_at) of the version not reached yet.
    target: tuple[int, float] | None = None
    report: Freshness | None = None


class FreshnessTracker:
    """One per process, living as long as the shared backend."""

    def __init__(self, settings: FreshnessSettings | None = None) -> None:
        self.settings = settings or FreshnessSettings()
        self._tables: dict[TableName, _TableState] = {}
        self._lock = threading.Lock()

    def _state(self, table: TableName) -> _TableState:
        with self._lock:
            state = self._tables.get(table)
            if state is None:
                state = self._tables[table] = _TableState(lock=threading.Lock())
            return state

    def ensure_fresh(
        self,
        backend: LanceBackend,
        table: TableName,
        published: PublishedVersion | None,
        *,
        now: float,
    ) -> Freshness:
        """Swap the read handle if needed; say how fresh it is.

        ``TableMissing`` and ``BackendUnavailable`` from a refresh go to the
        caller (empty result with a reason); no table is created.
        """
        state = self._state(table)
        settings = self.settings
        with state.lock:
            # One refresh at a time per table; threads that waited use the
            # version it reached.
            since = (
                None if state.last_refresh_at is None else now - state.last_refresh_at
            )
            opened = backend.version(table)
            refresh = False
            if published is not None and (
                state.epoch is not None and published.epoch != state.epoch
            ):
                # The writer found lost versions: a version number seen
                # before may now hold other contents.
                refresh = True
                state.target = None
            elif since is None or since >= settings.refresh_interval:
                refresh = True
            elif published is None:
                refresh = since >= settings.refresh_min_interval
            elif opened >= published.version:
                refresh = False
            elif since >= settings.refresh_min_interval:
                refresh = True
            if refresh:
                opened = backend.refresh(table)
                state.last_refresh_at = now
            if published is not None:
                state.epoch = published.epoch
            freshness = self._judge(state, table, opened, published, now)
            state.report = freshness
            return freshness

    def _judge(
        self,
        state: _TableState,
        table: TableName,
        opened: int,
        published: PublishedVersion | None,
        now: float,
    ) -> Freshness:
        if published is None or opened >= published.version:
            state.target = None
            return Freshness(
                table=table,
                opened=opened,
                epoch=state.epoch,
                published=None if published is None else published.version,
                state="current",
                behind_since=None,
                lag_seconds=None,
                last_refresh_at=state.last_refresh_at,
            )
        if state.target is None or opened >= state.target[0]:
            # A new target: the first version not reached, or a newer one
            # after the reader reached the previous target.
            state.target = (published.version, published.written_at)
        behind_since = state.target[1]
        lag = now - behind_since
        return Freshness(
            table=table,
            opened=opened,
            epoch=state.epoch,
            published=published.version,
            state="catching_up" if lag <= self.settings.stale_grace else "stale",
            behind_since=behind_since,
            lag_seconds=lag,
            last_refresh_at=state.last_refresh_at,
        )

    def report(self, table: TableName) -> Freshness | None:
        """The last judgement for ``table`` (for status pages; no I/O)."""
        with self._lock:
            state = self._tables.get(table)
        return None if state is None else state.report
