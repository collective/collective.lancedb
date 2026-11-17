"""Purging the RAM cache of this process when the index becomes ready.

While the index is being built, a page answered with a notice (a
collection showing nothing) may be kept in plone.app.caching's RAM cache.
When the index becomes ready, those pages must not be served again. The RAM
cache is per process, so the process that writes the marker purges after
its commit, and every other process purges when its search gate first sees
the marker turn ready. There is no way to purge only this add-on's pages:
the whole RAM cache of the process is invalidated, once per build.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

READY = "ready"

_lock = threading.Lock()
#: site id -> the marker state this process last saw.
_seen: dict[str, str | None] = {}


def ram_cache() -> Any | None:
    """The process's RAM cache utility, or None without one."""
    try:
        from zope.component import queryUtility
        from zope.ramcache.interfaces.ram import IRAMCache
    except ImportError:
        return None
    return queryUtility(IRAMCache)


def invalidate_all() -> None:
    """Empty the process's RAM cache; a failure is logged, never raised."""
    cache = ram_cache()
    if cache is None:
        return
    try:
        cache.invalidateAll()
    except Exception as exc:
        logger.warning("the RAM cache could not be purged (%s)", type(exc).__name__)


def purge_after_commit(site: Any) -> None:
    """Empty the RAM cache once the transaction that wrote to ``site``
    has committed.

    The hook goes on the transaction of the site's own connection (a
    worker may use a transaction manager of its own). Purging before the
    commit could let a request that still sees the marker building put a
    "being prepared" page back into the cache.
    """
    import transaction

    connection = getattr(site, "_p_jar", None)
    manager = getattr(connection, "transaction_manager", None) or transaction.manager

    def hook(success: bool) -> None:
        if success:
            invalidate_all()

    manager.get().addAfterCommitHook(hook)


def note_marker_state(site_id: str, state: str | None) -> None:
    """Remember the state the gate read; purge when it turned ready.

    Purges only on a change from a state seen before that was not ready:
    a process that sees a site for the first time has no notice page of it
    to forget.
    """
    with _lock:
        known = site_id in _seen
        before = _seen.get(site_id)
        _seen[site_id] = state
    if known and before != READY and state == READY:
        invalidate_all()
