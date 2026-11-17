"""Give the lease back on SIGTERM.

Python's default SIGTERM ends the process without running ``atexit``, so a
stopped writer would keep its lease until it expired. The handler is put in
place only where nothing else handles SIGTERM, and only from the main
thread. This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


def install_sigterm(stop: Callable[[], None]) -> bool:
    """Run ``stop`` on SIGTERM, then exit. False when not installed."""
    if threading.current_thread() is not threading.main_thread():
        logger.warning("SIGTERM handler not installed: not the main thread")
        return False
    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        # Another server or library handles SIGTERM already.
        return False

    def handler(signum: int, frame: Any) -> None:
        try:
            stop()
        finally:
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, handler)
    return True
