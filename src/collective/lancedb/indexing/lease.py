"""The writer lease: which process may write to LanceDB.

One record in the ZODB root, for the whole database and its LanceDB
directory (not per site: one worker per process serves every site). It is
read and written through its own connection and transaction, never in the
worker's batch, so failing to get the lease never undoes a batch.

Exclusion comes from ZODB conflicts: when two processes take the lease at
once, the later commit gets a ConflictError and loses.

This is an effort, not a guarantee: there is no fencing token. Overlaps in
sequence (an old owner waking up after expiry and writing later) are caught
by the generation comparison, since every write refreshes the table first.
Overlaps at the same moment are not; they can leave a uid with two rows,
which the duplicate checks find and repair. The record holds built-in types
only, so removing the package leaves the root readable.
"""

from __future__ import annotations

import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from typing import Literal

import transaction
from persistent.mapping import PersistentMapping
from ZODB.POSException import ConflictError

LEASE_KEY = "collective.lancedb.lease"

Previous = Literal["self", "none", "expired"]


@dataclass(frozen=True)
class Lease:
    owner: str
    #: Wall clock, epoch seconds.
    until: float
    acquired_at: float


@dataclass(frozen=True)
class Acquired:
    lease: Lease
    #: self: extended; none: nobody held it; expired: taken over.
    previous: Previous


def new_writer_id() -> str:
    """``<hostname>:<pid>:<8 hex digits>``, unique per process start."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@contextmanager
def _session(db: Any) -> Iterator[tuple[Any, Any]]:
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    try:
        manager.begin()
        yield connection, manager
    finally:
        manager.abort()
        connection.close()


def _as_lease(record: Any) -> Lease | None:
    if record is None:
        return None
    try:
        return Lease(
            owner=str(record["owner"]),
            until=float(record["until"]),
            acquired_at=float(record["acquired_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def read(db: Any) -> Lease | None:
    """The current lease, or None."""
    with _session(db) as (connection, _manager):
        return _as_lease(connection.root().get(LEASE_KEY))


def take(
    connection: Any, manager: Any, owner: str, *, now: float, ttl: float
) -> Acquired | None:
    """Take or extend the lease in an open session; None if not allowed or
    lost to a concurrent commit."""
    root = connection.root()
    current = _as_lease(root.get(LEASE_KEY))
    previous: Previous
    if current is None:
        previous = "none"
    elif current.owner == owner:
        previous = "self"
    elif now > current.until:
        # Strictly after: at the exact expiry two clocks could both think
        # they hold it.
        previous = "expired"
    else:
        return None
    acquired_at = current.acquired_at if current and previous == "self" else now
    root[LEASE_KEY] = PersistentMapping(
        {"owner": owner, "until": now + ttl, "acquired_at": acquired_at}
    )
    try:
        manager.commit()
    except ConflictError:
        manager.abort()
        return None
    return Acquired(Lease(owner, now + ttl, acquired_at), previous)


def acquire(db: Any, owner: str, *, now: float, ttl: float) -> Acquired | None:
    """Take the lease if it is free, ours, or expired."""
    with _session(db) as (connection, manager):
        return take(connection, manager, owner, now=now, ttl=ttl)


def release(db: Any, owner: str) -> bool:
    """Give the lease back, if ``owner`` holds it."""
    with _session(db) as (connection, manager):
        root = connection.root()
        current = _as_lease(root.get(LEASE_KEY))
        if current is None or current.owner != owner:
            return False
        del root[LEASE_KEY]
        try:
            manager.commit()
        except ConflictError:
            manager.abort()
            return False
        return True


class KeepAlive:
    """What happened while the lease was being kept alive."""

    def __init__(self) -> None:
        self._lost = threading.Event()
        self._exceeded = threading.Event()

    @property
    def lost(self) -> bool:
        """An extension failed: another process may hold the lease now."""
        return self._lost.is_set()

    @property
    def exceeded(self) -> bool:
        """``max_seconds`` passed and extending stopped."""
        return self._exceeded.is_set()

    def may_continue(self) -> bool:
        """For ``maintain(should_continue=...)``: false once the lease was
        lost or extending stopped."""
        return not (self.lost or self.exceeded)

    @classmethod
    def stopped(cls) -> KeepAlive:
        """One that says no from the start: for a step that must not begin,
        in a tick that already stopped."""
        keep = cls()
        keep._lost.set()
        return keep


@contextmanager
def lease_keepalive(
    db: Any,
    owner: str,
    *,
    ttl: float,
    max_seconds: float,
    clock: Callable[[], float] = time.time,
) -> Iterator[KeepAlive]:
    """Extend the lease every third of ``ttl`` while the block runs.

    For work that may outlast the lease (maintenance, scanning for
    duplicates). The caller checks ``lost`` between steps and stops when it
    is set. Extending stops after ``max_seconds``, so that work stuck in
    native code does not keep the lease forever.
    """
    keep = KeepAlive()
    stop = threading.Event()
    started = clock()

    def run() -> None:
        while not stop.wait(ttl / 3):
            now = clock()
            if now - started > max_seconds:
                keep._exceeded.set()
                return
            if acquire(db, owner, now=now, ttl=ttl) is None:
                keep._lost.set()
                return

    thread = threading.Thread(target=run, name="collective.lancedb-keepalive")
    thread.daemon = True
    thread.start()
    try:
        yield keep
    finally:
        stop.set()
        thread.join()
