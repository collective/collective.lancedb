"""Two writer processes on one ZEO server and one LanceDB directory.

Each writer is a separate Python process (tests/zeo/writer_process.py) with
the product's worker and SIGTERM handler; they compete for the lease.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.zeo, pytest.mark.lancedb, pytest.mark.slow]

WRITER = Path(__file__).with_name("writer_process.py")
SITE = "/a"


@dataclass
class Cluster:
    address: tuple[str, int]
    directory: Path
    logs: Path
    processes: dict[str, subprocess.Popen[bytes]]
    ttl: float

    def start(self, name: str) -> None:
        log = self.logs / f"{name}.jsonl"
        self.processes[name] = subprocess.Popen(
            [
                sys.executable,
                str(WRITER),
                f"{self.address[0]}:{self.address[1]}",
                str(self.directory),
                str(self.ttl),
                str(log),
            ]
        )

    def lines(self, name: str) -> list[dict[str, Any]]:
        log = self.logs / f"{name}.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines() if line]

    def holding(self, name: str) -> list[float]:
        return [line["t"] for line in self.lines(name) if line.get("holds")]

    def wait_until(self, condition: Any, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.1)
        return False


def connect(address: tuple[str, int]) -> Any:
    import ZEO

    return ZEO.DB(address)


def add_jobs(address: tuple[str, int], uids: list[str]) -> None:
    import transaction
    from persistent.mapping import PersistentMapping
    from ZODB.POSException import ConflictError

    db = connect(address)
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    try:
        # Like the publisher, an edit that meets the worker is tried again.
        for attempt in range(5):
            manager.begin()
            site = connection.root()["sites"][SITE]
            for uid in uids:
                site["docs"][uid] = PersistentMapping({"title": uid})
                site["outbox"].add(uid, "upsert", now=time.time_ns() // 1000)
            try:
                manager.commit()
                return
            except ConflictError:
                manager.abort()
                if attempt == 4:
                    raise
    finally:
        connection.close()
        db.close()


def report(cluster: Cluster, backend: Any, table: Any, uids: list[str]) -> str:
    """What the cluster looks like when the test gives up waiting."""
    import transaction

    from collective.lancedb.indexing import lease

    db = connect(cluster.address)
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    try:
        held = lease.read(db)
        outbox = connection.root()["sites"][SITE]["outbox"]
        states = outbox.count_states()
        pending = sorted(
            record["uid"]
            for record in outbox.jobs.values()
            if record["state"] == "pending"
        )
    finally:
        connection.close()
        db.close()
    rows: dict[str, Any] = {}
    if backend.table_exists(table):
        backend.refresh(table)
        rows = backend.row_states(table, uids)
    missing = sorted(set(uids) - set(rows))
    lines = [
        f"now={time.time():.2f}",
        f"lease={held}",
        f"outbox states={states} pending uids={pending[:10]} ({len(pending)})",
        f"rows={len(rows)} missing={missing[:10]} ({len(missing)})",
    ]
    for name, process in cluster.processes.items():
        tail = cluster.lines(name)[-3:]
        lines.append(f"{name}: returncode={process.poll()} last={tail}")
    return "\n".join(lines)


def make_cluster(tmp_path: Path, ttl: float) -> Iterator[Cluster]:
    import transaction
    import ZEO
    from persistent.mapping import PersistentMapping

    from collective.lancedb.indexing.outbox import Outbox
    from collective.lancedb.indexing.state import WriterState

    address, stop = ZEO.server(path=str(tmp_path / "Data.fs"))
    db = connect(address)
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    connection.root()["sites"] = PersistentMapping(
        {
            SITE: PersistentMapping(
                {
                    "outbox": Outbox(),
                    "state": WriterState(),
                    "docs": PersistentMapping(),
                }
            )
        }
    )
    manager.commit()
    connection.close()
    db.close()
    logs = tmp_path / "logs"
    logs.mkdir()
    cluster = Cluster(address, tmp_path / "lancedb", logs, {}, ttl)
    try:
        yield cluster
    finally:
        for process in cluster.processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(10)
        stop()


@pytest.fixture
def short_lease(tmp_path: Path) -> Iterator[Cluster]:
    yield from make_cluster(tmp_path, ttl=3.0)


@pytest.fixture
def long_lease(tmp_path: Path) -> Iterator[Cluster]:
    yield from make_cluster(tmp_path, ttl=60.0)


def test_only_one_process_holds_the_lease(short_lease: Cluster) -> None:
    cluster = short_lease
    cluster.start("a")
    cluster.start("b")
    time.sleep(20)
    a, b = cluster.holding("a"), cluster.holding("b")
    assert a or b
    # A process that holds the lease logs it after every tick (about every
    # 0.2 s); the other one never logs holding within that time.
    for t in a:
        assert not any(abs(t - u) < 0.25 for u in b), t


def test_sigterm_hands_over_without_waiting_ttl(long_lease: Cluster) -> None:
    cluster = long_lease
    cluster.start("a")
    assert cluster.wait_until(lambda: cluster.holding("a"), 30)
    cluster.start("b")
    time.sleep(2)
    assert not cluster.holding("b")
    stopped = time.time()
    cluster.processes["a"].send_signal(signal.SIGTERM)
    assert cluster.processes["a"].wait(15) is not None
    # With a 60 s lease, only a lease given back on SIGTERM lets b take
    # over this soon.
    assert cluster.wait_until(lambda: cluster.holding("b"), 15)
    assert cluster.holding("b")[0] - stopped < 15


def test_sigkill_hands_over_after_expiry(short_lease: Cluster) -> None:
    cluster = short_lease
    cluster.start("a")
    assert cluster.wait_until(lambda: cluster.holding("a"), 30)
    cluster.start("b")
    time.sleep(1)
    killed = time.time()
    os.kill(cluster.processes["a"].pid, signal.SIGKILL)
    assert cluster.wait_until(lambda: cluster.holding("b"), 15)
    taken = cluster.holding("b")[0] - killed
    assert taken >= cluster.ttl - 1  # not before the lease expired


def test_all_jobs_written_once_no_duplicates(short_lease: Cluster) -> None:
    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.schema import documents_table_name

    cluster = short_lease
    cluster.start("a")
    cluster.start("b")
    uids = [f"u{number:04d}" for number in range(200)]
    for start in range(0, 100, 10):
        add_jobs(cluster.address, uids[start : start + 10])
        time.sleep(0.3)
    # Hand over in the middle.
    holder = "a" if cluster.holding("a") else "b"
    stopped = time.time()
    cluster.processes[holder].send_signal(signal.SIGTERM)
    try:
        cluster.processes[holder].wait(15)
    except subprocess.TimeoutExpired:
        cluster.processes[holder].send_signal(signal.SIGUSR1)
        time.sleep(1)
        stacks = (cluster.logs / f"{holder}.jsonl.stacks").read_text()
        pytest.fail(f"{holder} did not end after SIGTERM; its stacks:\n{stacks}")
    for start in range(100, 200, 10):
        add_jobs(cluster.address, uids[start : start + 10])
        time.sleep(0.3)
    table = documents_table_name(SITE)
    backend = EmbeddedBackend(cluster.directory)

    def all_written() -> bool:
        if not backend.table_exists(table):
            return False
        backend.refresh(table)
        return set(backend.row_states(table, uids)) == set(uids)

    if not cluster.wait_until(all_written, 60):
        pytest.fail(
            f"not all rows written; SIGTERM to {holder} at {stopped:.2f}\n"
            + report(cluster, backend, table, uids)
        )
    assert backend.find_duplicate_uids(table, limit=10).uids == ()
    assert backend.count_rows(table) == len(uids)
