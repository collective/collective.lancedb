"""Give the lease back on SIGTERM.

Python's default SIGTERM ends the process without running ``atexit``, so a
stopped writer would keep its lease until it expired. The handler is put in
place only where nothing else handles SIGTERM, and only from the main
thread. This module imports neither Plone nor lancedb.

The handler only asks the worker to stop: it touches neither the database
nor any lock. It may run while its thread is inside a ZEO commit, and a
commit from the handler would wait for the lock that commit holds. The
worker gives the lease back itself, after its current tick.
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


#: How long the handler waits for the worker loop to give the lease back.
WAIT_SECONDS = 30.0


def install_sigterm(
    request_stop: Callable[[], None],
    *,
    wait: Callable[[float], object] | None = None,
) -> bool:
    """On SIGTERM, call ``request_stop`` (it must only set a flag).

    With ``wait`` (the loop runs in another thread, as in Zope), wait up to
    ``WAIT_SECONDS`` for the loop to give the lease back, then exit. Without
    it (the loop runs on this thread, as in a script), return: the
    interrupted tick finishes, the loop gives the lease back and returns.
    False when not installed."""
    if threading.current_thread() is not threading.main_thread():
        logger.warning("SIGTERM handler not installed: not the main thread")
        return False
    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        # Another server or library handles SIGTERM already.
        return False

    def handler(signum: int, frame: Any) -> None:
        request_stop()
        if wait is not None:
            wait(WAIT_SECONDS)  # waits only: no database, no lock
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, handler)
    return True
