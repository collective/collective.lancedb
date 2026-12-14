"""A writer process for the ZEO tests: connects to a ZEO server and runs
the worker against a real LanceDB directory until SIGTERM.

    python writer_process.py <host:port> <lancedb dir> <ttl> <log file> [mode]

By default the worker ticks in its own thread, as in Zope; with ``main``
the loop runs on the main thread, as in a script; ``slow-scan`` is the
thread mode with a duplicate scan that takes three times the lease's
lifetime (it logs when the scan starts and ends), after a binding of the
store that outlasts the lease (see ``slow-bind``); ``stall`` is the thread
mode with the worker's thread stopped once for twice the lease's lifetime
after its first tick holding the lease, as a process starved of CPU would
be (it logs when the stall starts and ends); ``slow-bind`` is the thread
mode with the binding of the store waiting half the lease's lifetime
between writing the marker and committing the record, as on a slow disk (it
logs when the wait starts and ends). Every 0.1 s a reporter thread
appends one JSON line: the time, whether the worker holds the lease, the
lease it took last (when it took it and until when), and how many rows it
wrote so far. The SIGTERM handler is the one the product installs.
"""

from __future__ import annotations

import faulthandler
import json
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ZEO

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.signals import install_sigterm
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings

#: The body version the tests give rows they write themselves
#: (``tests/versions.py``). This script runs on its own, without the tests
#: package on its path, so the value is repeated here.
TEST_VERSION = 1


@dataclass
class Session:
    site_id: str
    table: Any
    outbox: Any
    state: Any
    docs: Any

    def build_op(self, work: Any) -> Any:
        doc = self.docs.get(work.uid)
        if doc is None:
            return Tombstone(self.site_id, work.uid, work.generation)
        return DocumentRecord(
            self.site_id,
            work.uid,
            work.generation,
            doc["title"],
            None,
            "B",
            FilterColumns(("a",), None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )

    def begin_tick(self, now_us: int) -> None:
        return None

    def build_uids(self, after: Any, limit: int) -> list[str]:
        return []

    def on_table_created(self) -> None:
        return None

    def on_build_finished(self) -> None:
        return None

    def on_build_failed(self, reason: str) -> None:
        return None

    # No table switches or requests in these tests.

    def writes_held(self) -> str | None:
        return None

    def table_needs_reset(self) -> bool:
        return False

    def on_table_reset(self) -> None:
        return None

    def previous_table(self) -> Any:
        return None

    def take_requests(self) -> list[str]:
        return []

    def record_result(self, action: str, *, ok: bool, detail: str) -> None:
        return None

    def derived_tables(self) -> tuple[Any, ...]:
        return ()

    def upkeep_settings(self) -> Any:
        from collective.lancedb.indexing.upkeep import UpkeepSettings

        return UpkeepSettings()

    after_commit_hook: Any = None

    def after_apply(self, backend: Any, batch: Any, result: Any) -> None:
        return None

    def after_apply_failed(self, error: BaseException, batch: Any, result: Any) -> None:
        return None

    def after_commit(self, backend: Any, state: Any, **kwargs: Any) -> bool:
        if self.after_commit_hook is not None:
            self.after_commit_hook()
        return False


class Sites:
    def __init__(self, after_commit_hook: Any = None) -> None:
        self.after_commit_hook = after_commit_hook

    def site_ids(self, connection: Any) -> list[str]:
        return sorted(connection.root()["sites"])

    @contextmanager
    def open(self, connection: Any, site_id: str) -> Iterator[Session]:
        site = connection.root()["sites"][site_id]
        yield Session(
            site_id,
            documents_table_name(site_id),
            site["outbox"],
            site["state"],
            site["docs"],
            self.after_commit_hook,
        )


class StallOnce:
    """Stop the calling thread (the worker's) once, for ``seconds``."""

    def __init__(self, seconds: float, write: Any) -> None:
        self.seconds = seconds
        self.write = write
        self.done = False

    def __call__(self) -> None:
        if self.done:
            return
        self.done = True
        self.write({"event": "stall_start"})
        time.sleep(self.seconds)
        self.write({"event": "stall_end"})


class SlowScanBackend(EmbeddedBackend):
    """A duplicate scan longer than the lease: only the keepalive keeps it."""

    def __init__(self, directory: Path, seconds: float, write: Any) -> None:
        super().__init__(directory)
        self.seconds = seconds
        self.write = write

    def find_duplicate_uids(self, table: Any, *, limit: int) -> Any:
        self.write({"event": "scan_start"})
        time.sleep(self.seconds)
        found = super().find_duplicate_uids(table, limit=limit)
        self.write({"event": "scan_end"})
        return found


def slow_commits() -> None:
    """Hold the ZEO client's commit lock longer: wait before tpc_finish."""
    from ZEO.ClientStorage import ClientStorage

    original = ClientStorage.tpc_finish

    def tpc_finish(self: Any, *args: Any, **kwargs: Any) -> Any:
        time.sleep(0.3)
        return original(self, *args, **kwargs)

    ClientStorage.tpc_finish = tpc_finish  # type: ignore[method-assign]


def slow_binding(seconds: float, write: Any) -> None:
    """Wait ``seconds`` after the marker is written, before the binding's
    record is committed: a process killed then leaves the marker alone."""
    from collective.lancedb import store

    original = store.write_marker

    def write_marker(directory: Path, store_id: str) -> None:
        original(directory, store_id)
        write({"event": "bind_wait_start"})
        time.sleep(seconds)
        write({"event": "bind_wait_end"})

    store.write_marker = write_marker  # type: ignore[assignment]


def main() -> int:
    address, directory, ttl, log = sys.argv[1:5]
    mode = sys.argv[5] if len(sys.argv) > 5 else "thread"
    host, port = address.split(":")
    db = ZEO.DB((host, int(port)))
    out = open(log, "a", encoding="utf-8")  # noqa: SIM115

    def write(line: dict[str, Any]) -> None:
        out.write(json.dumps({"t": time.time(), **line}) + "\n")
        out.flush()

    backend = (
        SlowScanBackend(Path(directory), 3 * float(ttl), write)
        if mode == "slow-scan"
        else EmbeddedBackend(Path(directory))
    )
    settings = Settings(role=Role.WRITER, uri=Path(directory), client_home=Path("/"))
    margin = float(ttl) / 3
    stall = StallOnce(2 * float(ttl), write) if mode == "stall" else None
    if mode == "slow-bind":
        slow_binding(float(ttl) / 2, write)
    elif mode == "slow-scan":
        slow_binding(1.2 * float(ttl), write)
    worker = IndexWorker(
        db,
        Sites(stall),
        settings,
        backend_for=lambda root: backend,
        worker_settings=WorkerSettings(
            lease_ttl=float(ttl),
            write_margin=margin,
            poll_interval=0.1,
            poll_max_interval=0.3,
        ),
    )
    # The test asks for the stacks (SIGUSR1) when this process does not end.
    stacks = open(f"{log}.stacks", "w", encoding="utf-8")  # noqa: SIM115
    faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=True)

    def report() -> None:
        while not worker.stopped.is_set():
            status = worker.status()
            # The lease this process committed last. holds_lease is only
            # whether it keeps one in memory: a thread stopped past the
            # expiry still keeps it, until its next tick finds it taken.
            taken = worker._lease
            write(
                {
                    "holds": status.holds_lease,
                    "lease": None
                    if taken is None
                    else {"acquired_at": taken.acquired_at, "until": taken.until},
                    "rows": status.rows_written,
                    "id": worker.writer_id,
                }
            )
            time.sleep(0.1)

    write({"event": "start", "mode": mode})
    reporter = threading.Thread(target=report, daemon=True)
    if mode == "main":
        # A script: the loop runs on the main thread, which also gets the
        # signal. Commits are slowed, so SIGTERM usually lands inside one.
        slow_commits()
        install_sigterm(worker.request_stop)
        reporter.start()
        worker.run()  # returns after the tick that got the signal
    else:
        # As in a Zope process: the worker ticks in its own thread; the
        # handler waits for it to give the lease back, then exits.
        install_sigterm(worker.request_stop, wait=worker.stopped.wait)
        worker.start()
        reporter.start()
        while not worker.stopped.is_set():
            time.sleep(0.1)
    write({"event": "stopped"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
