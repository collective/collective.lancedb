"""One backend per process, shared by the request threads and the worker.

The kind follows the role: a writer gets ``EmbeddedBackend``, a reader
``ReadOnlyBackend``, ``none`` none at all (``BackendDisabled``). The
directory comes from ``store.resolve_uri``; every call compares the store
binding the backend was opened with to the one in the ZODB root (a small
cached mapping, no I/O) and opens again when it changed, so a process that
opened before the store was bound does not keep its own empty directory.

Nothing opens at import or while ZCML is read. A process forked from one
that had opened LanceDB does not use it: ``get_backend`` checks the pid
before taking any lock or touching any handle, and raises
``ForkedAfterOpen`` there, every time. Processes forked before anything was
opened open their own backend.

This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import ForkedAfterOpen
from collective.lancedb.backend.freshness import FreshnessTracker
from collective.lancedb.backend.interfaces import LanceBackend

_lock = threading.Lock()
_backend: LanceBackend | None = None
#: (store_id, path) of the binding the backend was opened with; None when
#: nothing was bound.
_opened_with: tuple[str, str] | None = None
#: The directory the backend was opened on.
_opened_uri: Path | None = None
#: The pid that opened the backend. Not changed by a refused child.
_opened_pid: int | None = None
#: A backend set by use_backend (tests).
_override: LanceBackend | None = None
#: When readers take in new versions; lives as long as the backend.
_tracker = FreshnessTracker()


def freshness_tracker() -> FreshnessTracker:
    """The process's tracker of read versions."""
    return _tracker


def forked_after_open() -> bool:
    """Whether this process was forked from one that had opened LanceDB."""
    return _opened_pid is not None and _opened_pid != os.getpid()


def _refuse_if_forked() -> None:
    # Module variables and the pid only: no lock, no lancedb.
    if forked_after_open():
        raise ForkedAfterOpen("LanceDB was opened before this process was forked")


def _binding_key(root: Mapping[str, Any]) -> tuple[str, str] | None:
    from collective.lancedb.store import read_binding

    binding = read_binding(root)
    return None if binding is None else (binding.store_id, str(binding.path))


def get_backend(root: Mapping[str, Any]) -> LanceBackend:
    """The backend of this process; ``root`` is the ZODB root."""
    _refuse_if_forked()
    if _override is not None:
        return _override
    from collective.lancedb.config import Role
    from collective.lancedb.config import current_settings

    settings = current_settings()
    if settings.role is Role.NONE:
        raise BackendDisabled("this process has the role none")
    global _backend, _opened_with, _opened_uri, _opened_pid
    key = _binding_key(root)
    with _lock:
        if _backend is not None and key is not None and _opened_with == key:
            return _backend
        from collective.lancedb.store import resolve_uri

        # Without a binding this is decided again on every call (no I/O), so
        # that a binding made later is followed and the default directory is
        # not kept.
        uri = resolve_uri(root, settings)
        if _backend is not None and _opened_with == key and _opened_uri == uri:
            return _backend
        if _backend is not None:
            _backend.close()
        backend: LanceBackend
        if settings.role is Role.READER:
            from collective.lancedb.backend.readonly import ReadOnlyBackend

            backend = ReadOnlyBackend(uri)
        else:
            from collective.lancedb.backend.embedded import EmbeddedBackend

            backend = EmbeddedBackend(uri)
        _backend = backend
        _opened_with = key
        _opened_uri = uri
        _opened_pid = os.getpid()
        return backend


def peek_backend() -> LanceBackend | None:
    """The open backend, without opening one (for status pages)."""
    if forked_after_open():
        return None
    return _override if _override is not None else _backend


def reset_backend() -> None:
    """Close and forget the backend (tests). In a forked child, nothing is
    closed and nothing changes."""
    global _backend, _opened_with, _opened_uri, _opened_pid, _tracker
    if forked_after_open():
        return
    with _lock:
        if _backend is not None:
            _backend.close()
        _tracker = FreshnessTracker()
        _backend = None
        _opened_with = None
        _opened_uri = None
        _opened_pid = None


@contextmanager
def use_backend(backend: LanceBackend) -> Iterator[None]:
    """Use ``backend`` inside the block (tests)."""
    global _override
    previous = _override
    _override = backend
    try:
        yield
    finally:
        _override = previous
