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

    def start(self, name: str, mode: str = "thread") -> None:
        log = self.logs / f"{name}.jsonl"
        self.processes[name] = subprocess.Popen(
            [
                sys.executable,
                str(WRITER),
                f"{self.address[0]}:{self.address[1]}",
                str(self.directory),
                str(self.ttl),
                str(log),
                mode,
            ]
        )

    def stacks(self, name: str) -> str:
        """Ask a process that does not end for its stacks."""
        self.processes[name].send_signal(signal.SIGUSR1)
        time.sleep(1)
        return (self.logs / f"{name}.jsonl.stacks").read_text()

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
        stacks = cluster.stacks(holder)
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


def test_sigterm_during_commit_in_main_thread_loop_does_not_hang(
    long_lease: Cluster,
) -> None:
    import threading

    cluster = long_lease
    cluster.start("a", mode="main")  # commits slowed, loop on the main thread
    assert cluster.wait_until(lambda: cluster.holding("a"), 30)
    cluster.start("b")
    done = threading.Event()

    def keep_editing() -> None:
        # Work for every tick of a: its commits are what SIGTERM interrupts.
        number = 0
        while not done.is_set():
            add_jobs(cluster.address, [f"e{number:05d}"])
            number += 1
            time.sleep(0.05)

    editor = threading.Thread(target=keep_editing, daemon=True)
    editor.start()
    try:
        time.sleep(2)
        stopped = time.time()
        cluster.processes["a"].send_signal(signal.SIGTERM)
        try:
            returncode = cluster.processes["a"].wait(15)
        except subprocess.TimeoutExpired:
            pytest.fail("a hung after SIGTERM; its stacks:\n" + cluster.stacks("a"))
        assert returncode == 0
        assert cluster.lines("a")[-1].get("event") == "stopped"
        # The lease was given back: b takes it long before the 60 s TTL.
        assert cluster.wait_until(lambda: cluster.holding("b"), 15)
        assert cluster.holding("b")[0] - stopped < 15
    finally:
        done.set()
        editor.join(10)


def test_sigterm_handler_does_not_touch_zodb(long_lease: Cluster) -> None:
    import threading

    import transaction
    from tests.zeo.writer_process import Sites
    from ZODB.DB import DB

    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.indexing import lease
    from collective.lancedb.indexing.signals import install_sigterm
    from collective.lancedb.indexing.worker import IndexWorker
    from collective.lancedb.indexing.worker import WorkerSettings

    cluster = long_lease
    db = connect(cluster.address)
    settings = Settings(
        role=Role.WRITER, uri=cluster.directory, client_home=cluster.directory
    )
    from collective.lancedb.backend.embedded import EmbeddedBackend

    backend = EmbeddedBackend(cluster.directory)
    worker = IndexWorker(
        db,
        Sites(),  # type: ignore[arg-type]
        settings,
        backend_for=lambda root: backend,
        worker_settings=WorkerSettings(
            lease_ttl=60, write_margin=20, poll_interval=0.1, poll_max_interval=0.3
        ),
    )
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    main = threading.main_thread()
    in_handler = threading.Event()
    touched: list[str] = []
    original_open, original_commit = DB.open, transaction.TransactionManager.commit

    def guard(name: str, original: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if in_handler.is_set() and threading.current_thread() is main:
                touched.append(name)
                raise AssertionError(f"the handler called {name}")
            return original(*args, **kwargs)

        return call

    def request_stop() -> None:
        in_handler.set()
        worker.request_stop()

    try:
        DB.open = guard("DB.open", original_open)  # type: ignore[method-assign]
        transaction.TransactionManager.commit = guard(  # type: ignore[method-assign]
            "commit", original_commit
        )
        assert install_sigterm(request_stop, wait=worker.stopped.wait)
        worker.start()
        assert cluster.wait_until(lambda: worker.status().holds_lease, 30)
        with pytest.raises(SystemExit):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)  # the handler runs here and exits
        in_handler.clear()
        assert touched == []
        assert worker.stopped.is_set()  # the loop gave the lease back
        assert lease.read(db) is None or lease.read(db).owner != worker.writer_id
    finally:
        in_handler.clear()
        DB.open = original_open  # type: ignore[method-assign]
        transaction.TransactionManager.commit = original_commit  # type: ignore[method-assign]
        signal.signal(signal.SIGTERM, previous)
        worker.stop(5)
        db.close()
        backend.close()


def test_long_scan_does_not_cause_a_takeover(short_lease: Cluster) -> None:
    from collective.lancedb.indexing import lease

    cluster = short_lease
    # An earlier writer left an expired lease: the next one takes it over
    # and scans for duplicates two lifetimes later, for three lifetimes.
    db = connect(cluster.address)
    lease.acquire(db, "earlier-process", now=time.time() - 10 * cluster.ttl, ttl=1)
    db.close()
    add_jobs(cluster.address, ["u1", "u2"])  # the scanned table exists
    cluster.start("a", mode="slow-scan")
    assert cluster.wait_until(lambda: cluster.holding("a"), 30)
    cluster.start("b")

    def scan_ended() -> bool:
        return any(line.get("event") == "scan_end" for line in cluster.lines("a"))

    assert cluster.wait_until(scan_ended, 60), report_scan(cluster)
    events = {
        line["event"]: line["t"] for line in cluster.lines("a") if "event" in line
    }
    started, ended = events["scan_start"], events["scan_end"]
    assert ended - started >= 3 * cluster.ttl - 0.5
    # The keepalive extended the lease all along: b never held it during
    # the scan, and a still holds it after.
    assert not [t for t in cluster.holding("b") if started <= t <= ended]
    assert cluster.wait_until(
        lambda: any(t > ended for t in cluster.holding("a")), 10
    ), report_scan(cluster)


def report_scan(cluster: Cluster) -> str:
    from collective.lancedb.indexing import lease

    db = connect(cluster.address)
    try:
        held = lease.read(db)
    finally:
        db.close()
    tails = {name: cluster.lines(name)[-5:] for name in cluster.processes}
    return f"lease={held} tails={tails}"
