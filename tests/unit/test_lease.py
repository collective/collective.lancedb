from __future__ import annotations

import threading
from typing import Any

import pytest
import transaction

from collective.lancedb.indexing import lease
from collective.lancedb.indexing.lease import LEASE_KEY
from collective.lancedb.indexing.lease import acquire
from collective.lancedb.indexing.lease import lease_keepalive
from collective.lancedb.indexing.lease import new_writer_id
from collective.lancedb.indexing.lease import read
from collective.lancedb.indexing.lease import release

T0 = 1_800_000_000.0
TTL = 60.0


def test_acquire_when_free(file_db: Any) -> None:
    got = acquire(file_db, "a", now=T0, ttl=TTL)
    assert got is not None
    assert got.previous == "none"
    assert read(file_db) == got.lease
    assert got.lease.until == T0 + TTL


def test_owner_extends(file_db: Any) -> None:
    acquire(file_db, "a", now=T0, ttl=TTL)
    got = acquire(file_db, "a", now=T0 + 10, ttl=TTL)
    assert got is not None
    assert got.previous == "self"
    assert got.lease.until == T0 + 10 + TTL
    assert got.lease.acquired_at == T0


def test_other_cannot_take_before_expiry(file_db: Any) -> None:
    acquire(file_db, "a", now=T0, ttl=TTL)
    assert acquire(file_db, "b", now=T0 + TTL - 1, ttl=TTL) is None
    held = read(file_db)
    assert held is not None
    assert held.owner == "a"


def test_not_taken_at_exact_expiry(file_db: Any) -> None:
    acquire(file_db, "a", now=T0, ttl=TTL)
    assert acquire(file_db, "b", now=T0 + TTL, ttl=TTL) is None


def test_expired_is_taken_and_reported_as_expired(file_db: Any) -> None:
    acquire(file_db, "a", now=T0, ttl=TTL)
    got = acquire(file_db, "b", now=T0 + TTL + 0.001, ttl=TTL)
    assert got is not None
    assert got.previous == "expired"
    assert got.lease.owner == "b"


def test_concurrent_acquire_one_wins(file_db: Any) -> None:
    sessions = []
    for _ in range(2):
        manager = transaction.TransactionManager()
        connection = file_db.open(transaction_manager=manager)
        manager.begin()
        connection.root().get(LEASE_KEY)  # both read the free lease
        sessions.append((connection, manager))
    first = lease.take(*sessions[0], "a", now=T0, ttl=TTL)
    second = lease.take(*sessions[1], "b", now=T0, ttl=TTL)
    assert first is not None
    assert second is None
    for connection, manager in sessions:
        manager.abort()
        connection.close()
    held = read(file_db)
    assert held is not None
    assert held.owner == "a"


def test_release_only_by_owner(file_db: Any) -> None:
    acquire(file_db, "a", now=T0, ttl=TTL)
    assert not release(file_db, "b")
    assert read(file_db) is not None
    assert release(file_db, "a")
    assert read(file_db) is None
    assert not release(file_db, "a")
    got = acquire(file_db, "b", now=T0 + 1, ttl=TTL)
    assert got is not None
    assert got.previous == "none"


def test_lease_commit_carries_nothing_else(file_db: Any) -> None:
    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    connection.root()["work"] = 1  # pending in another transaction
    acquire(file_db, "a", now=T0, ttl=TTL)
    manager.abort()
    connection.close()
    check = file_db.open()
    assert "work" not in check.root()
    assert LEASE_KEY in check.root()
    check.close()


def test_writer_ids_are_unique() -> None:
    first, second = new_writer_id(), new_writer_id()
    assert first != second
    assert first.count(":") == 2


class Clock:
    def __init__(self) -> None:
        self.now = T0
        self.lock = threading.Lock()

    def __call__(self) -> float:
        with self.lock:
            return self.now

    def advance(self, seconds: float) -> None:
        with self.lock:
            self.now += seconds


def test_keepalive_extends_while_the_block_runs(file_db: Any) -> None:
    clock = Clock()
    acquire(file_db, "a", now=T0, ttl=0.3)
    with lease_keepalive(file_db, "a", ttl=0.3, max_seconds=60, clock=clock) as keep:
        clock.advance(10)
        threading.Event().wait(0.35)
    held = read(file_db)
    assert held is not None
    assert held.until == pytest.approx(T0 + 10 + 0.3)
    assert not keep.lost
    assert not keep.exceeded


def test_keepalive_reports_a_lost_lease(file_db: Any) -> None:
    clock = Clock()
    acquire(file_db, "b", now=T0, ttl=600)
    with lease_keepalive(file_db, "a", ttl=0.3, max_seconds=60, clock=clock) as keep:
        threading.Event().wait(0.35)
    assert keep.lost


def test_keepalive_stops_after_max_seconds(file_db: Any) -> None:
    clock = Clock()
    acquire(file_db, "a", now=T0, ttl=0.3)
    with lease_keepalive(file_db, "a", ttl=0.3, max_seconds=5, clock=clock) as keep:
        clock.advance(6)
        threading.Event().wait(0.35)
    assert keep.exceeded
    assert not keep.lost


def test_keepalive_may_continue_until_lost(file_db: Any) -> None:
    clock = Clock()
    acquire(file_db, "b", now=T0, ttl=600)
    with lease_keepalive(file_db, "a", ttl=0.3, max_seconds=60, clock=clock) as keep:
        assert keep.may_continue()
        threading.Event().wait(0.35)
        assert not keep.may_continue()


def test_may_continue_is_false_when_lost_or_exceeded(file_db: Any) -> None:
    clock = Clock()
    acquire(file_db, "a", now=T0, ttl=600)
    with lease_keepalive(file_db, "a", ttl=0.3, max_seconds=5, clock=clock) as keep:
        assert keep.may_continue()
        clock.now += 6  # past max_seconds: the keepalive gives up
        deadline = threading.Event()
        timer = threading.Timer(10, deadline.set)
        timer.start()
        try:
            while not keep.exceeded:
                assert not deadline.wait(0.01), "the keepalive did not give up"
        finally:
            timer.cancel()
        assert not keep.lost
        assert not keep.may_continue()
