"""A writer process for the ZEO tests: connects to a ZEO server and runs
the worker against a real LanceDB directory until SIGTERM.

    python writer_process.py <host:port> <lancedb dir> <ttl> <log file>

The worker ticks in its own thread; every 0.1 s the main thread appends
one JSON line: the time, whether the worker holds the lease, and how many
rows it wrote so far. The SIGTERM handler is the one the product installs.
"""

from __future__ import annotations

import faulthandler
import json
import signal
import sys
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
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings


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


class Sites:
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
        )


def main() -> int:
    address, directory, ttl, log = sys.argv[1:5]
    host, port = address.split(":")
    db = ZEO.DB((host, int(port)))
    backend = EmbeddedBackend(Path(directory))
    settings = Settings(role=Role.WRITER, uri=Path(directory), client_home=Path("/"))
    margin = float(ttl) / 3
    worker = IndexWorker(
        db,
        Sites(),
        settings,
        backend_for=lambda root: backend,
        worker_settings=WorkerSettings(
            lease_ttl=float(ttl),
            write_margin=margin,
            poll_interval=0.1,
            poll_max_interval=0.3,
        ),
    )
    stopping = {"now": False}

    def stop() -> None:
        stopping["now"] = True
        worker.stop()

    install_sigterm(stop)
    # The test asks for the stacks (SIGUSR1) when this process does not end.
    stacks = open(f"{log}.stacks", "w", encoding="utf-8")  # noqa: SIM115
    faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=True)
    with open(log, "a", encoding="utf-8") as out:
        out.write(json.dumps({"t": time.time(), "event": "start"}) + "\n")
        out.flush()
        # As in a Zope process: the worker ticks in its own thread and the
        # main thread only gets the signal. A SIGTERM handler that releases
        # the lease while the same thread is inside a ZEO commit deadlocks
        # on the client's commit lock.
        worker.start()
        while not stopping["now"]:
            status = worker.status()
            out.write(
                json.dumps(
                    {
                        "t": time.time(),
                        "holds": status.holds_lease,
                        "rows": status.rows_written,
                        "id": worker.writer_id,
                    }
                )
                + "\n"
            )
            out.flush()
            time.sleep(0.1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
