"""Start and stop the process's worker.

The worker starts with the first request a writer process publishes: start
events are the same for servers and for scripts (``zconsole run``), and
scripts must not compete for the lease. The database opened event only
reads the settings (a misspelt role stops the start-up there) and keeps the
database for later.

A process forked from one that had opened LanceDB runs no worker: LanceDB
is not used after such a fork.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
from typing import Any

from collective.lancedb.backend.shared import forked_after_open
from collective.lancedb.compat import VERIFIED_PAIRS
from collective.lancedb.compat import check_installed
from collective.lancedb.config import Role
from collective.lancedb.config import current_settings
from collective.lancedb.embedding.provider import embedding_threads
from collective.lancedb.indexing.worker import IndexWorker

logger = logging.getLogger(__name__)

_db: Any = None
_worker: IndexWorker | None = None
_lock = threading.Lock()
_warned_fork = False
_warned_pair = False
#: The thread loading the embedding model (kept for tests to join).
_preload_thread: threading.Thread | None = None
#: Whether this reader process started its preload.
_reader_preloaded = False


def on_database_opened(event: Any) -> None:
    """``IDatabaseOpenedWithRoot``: check the settings, keep the database."""
    global _db
    current_settings()  # ConfigurationError stops the start-up here
    # A wrong thread count stops it too, in every process: a typing mistake
    # must not quietly turn vector search off. Not set is no
    # mistake: vector search then just does not run.
    embedding_threads(os.environ)
    _db = event.database
    warn_pair_once()


def warn_pair_once() -> None:
    """Say once per process, whatever its role, when lancedb and pylance
    are not a verified pair. A pair outside the ranges also stops the
    writer (the worker checks it before taking the lease)."""
    global _warned_pair
    if _warned_pair:
        return
    _warned_pair = True
    report = check_installed()
    if report.status == "verified":
        return
    verified = ", ".join(f"{lancedb}/{pylance}" for lancedb, pylance in VERIFIED_PAIRS)
    if report.status == "out_of_range":
        # The start-up goes on; the worker does not become the writer.
        logger.error(
            "lancedb %s and pylance %s are outside the supported ranges; this "
            "process does not write (verified pairs: %s)",
            report.lancedb,
            report.pylance,
            verified,
        )
        return
    logger.warning(
        "lancedb %s and pylance %s are not a verified pair (verified pairs: %s)",
        report.lancedb,
        report.pylance,
        verified,
    )


def on_process_starting(event: Any) -> None:
    """``IProcessStarting``: writers give the lease back on exit and on
    SIGTERM."""
    from collective.lancedb.indexing.signals import install_sigterm

    if current_settings().role is not Role.WRITER:
        return
    atexit.register(stop_worker)
    # SIGTERM only asks the worker to stop and waits for its thread to give
    # the lease back after the current tick; then the process exits.
    install_sigterm(request_stop_worker, wait=wait_worker_stopped)


def on_pub_start(event: Any) -> None:
    """``IPubStart``: a writer starts its worker with its first request; a
    reader starts loading the model of its hybrid search pages."""
    if _worker is not None or _reader_preloaded:  # one read on every request
        return
    if _db is None:
        return
    role = current_settings().role
    if role is Role.WRITER:
        start_worker(_db)
    elif role is Role.READER:
        start_reader_preload(_db)


def start_reader_preload(db: Any) -> None:
    """Once per reader process. A search that comes while the model loads
    is answered without waiting (the search page by keyword); a search
    that takes the model's lock first loads it in its request, as without
    a preload."""
    global _reader_preloaded
    with _lock:
        if _reader_preloaded:
            return
        _reader_preloaded = True
        _start_preload(db, reader=True)


def start_worker(db: Any) -> IndexWorker | None:
    global _worker, _warned_fork
    if forked_after_open():
        if not _warned_fork:
            logger.warning(
                "this process was forked after LanceDB was opened: no worker"
            )
            _warned_fork = True
        return None
    with _lock:
        if _worker is None:
            from collective.lancedb.indexing.plone import PloneSiteSource

            worker = IndexWorker(db, PloneSiteSource(), current_settings())
            worker.start()
            _worker = worker
            _start_preload(db)
        return _worker


def _start_preload(db: Any, *, reader: bool = False) -> None:
    """Load the embedding model once, in a daemon thread: a download or a
    load takes tens of seconds, and the worker's ticks must not wait for it
    (they only start the load again later). Nothing is loaded
    without the extra, the embedding threads or vector search switched on."""
    global _preload_thread

    def run() -> None:
        from collective.lancedb.indexing import plone

        try:
            plone._vectorize().preload_if_enabled(db, reader=reader)
        except Exception:
            logger.exception("loading the embedding model failed")

    thread = threading.Thread(
        target=run, name="collective.lancedb-preload", daemon=True
    )
    _preload_thread = thread
    thread.start()


def current_worker() -> IndexWorker | None:
    """The running worker; None in a process forked after opening LanceDB
    (the parent's thread does not exist there)."""
    if forked_after_open():
        return None
    return _worker


def request_stop_worker() -> None:
    """For the SIGTERM handler: no lock (the interrupted thread may hold
    it), no database."""
    worker = _worker
    if worker is not None:
        worker.request_stop()


def wait_worker_stopped(timeout: float) -> bool:
    """For the SIGTERM handler: wait only (no lock, no database)."""
    worker = _worker
    return worker is None or worker.stopped.wait(timeout)


def stop_worker() -> None:
    global _worker
    if forked_after_open():
        return
    with _lock:
        worker, _worker = _worker, None
    if worker is not None:
        worker.stop()
        # The cache counts are this process's only: the log keeps them.
        from collective.lancedb.vector.cache import log_cache_counts

        log_cache_counts()
