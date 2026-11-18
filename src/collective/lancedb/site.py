"""A Plone site's id for LanceDB, its table, and the way searches reach it."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from collective.lancedb.backend.freshness import Freshness
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName

logger = logging.getLogger(__name__)

#: Whether this process compared its pair with the writer's (spec 03 4.5).
_writer_pair_checked = False


def site_id_of(site: Any) -> str:
    """The site's physical path joined with ``/`` (``/Plone``)."""
    return "/".join(site.getPhysicalPath())


def active_table(site: Any) -> TableName:
    """The table searches and writes use for ``site``: the number the
    manifest records (table 1 when nothing is recorded), so a rebuild's
    switch or a build restart moves searches and the worker together.
    ``ManifestBroken`` when the record cannot be read."""
    from collective.lancedb.maintenance import manifest

    return manifest.active_table(site)


@dataclass(frozen=True)
class SearchHandle:
    backend: LanceBackend
    table: TableName
    site_id: str
    freshness: Freshness


def open_for_search(site: Any, *, now: float | None = None) -> SearchHandle:
    """The one way a search reaches LanceDB: the process's backend, the
    site's table, its read handle brought up to date with the version the
    writer published.

    Raises ``BackendDisabled`` (role none), ``BackendUnavailable`` (no
    directory) or ``TableMissing``; the table is never created here.
    """
    from collective.lancedb.backend.shared import freshness_tracker
    from collective.lancedb.backend.shared import get_backend
    from collective.lancedb.indexing.state import get_writer_state

    root = site._p_jar.root()
    backend = get_backend(root)
    _check_writer_pair(root)
    table = active_table(site)
    state = get_writer_state(site)
    published = None if state is None else state.published()
    freshness = freshness_tracker().ensure_fresh(
        backend, table, published, now=time.time() if now is None else now
    )
    return SearchHandle(backend, table, site_id_of(site), freshness)


#: The last time each extra table was taken up.
_extra_taken: dict[TableName, float] = {}
_extra_lock = threading.Lock()


def refresh_extra_table(
    handle: SearchHandle, table: TableName, *, now: float | None = None
) -> Freshness:
    """Bring this process's read handle of another table of the site up to
    date: the chunks table of vector search (spec 09 6.5).

    The writer publishes no version of it, so the handle is taken up by time
    alone, once per ``refresh_interval`` (30 seconds by default): checking
    the version at every search would cost readers a check per second.
    Raises ``TableMissing`` when the table is not there; it is never
    created here, and is looked for again at the next search.
    """
    from collective.lancedb.backend.shared import freshness_tracker

    tracker = freshness_tracker()
    now = time.time() if now is None else now
    with _extra_lock:
        taken = _extra_taken.get(table)
    # A tracker that never took the table up (a new one) has no report.
    report = tracker.report(table)
    if (
        taken is not None
        and report is not None
        and now - taken < tracker.settings.refresh_interval
    ):
        return report
    freshness = tracker.ensure_fresh(handle.backend, table, None, now=now)
    with _extra_lock:
        _extra_taken[table] = now
    return freshness


def _check_writer_pair(root: Any) -> None:
    """Warn once when the writer bound the store with another lancedb and
    pylance pair than this process has: hosts with different pairs open the
    same tables. Searches go on; the check waits until a writer bound it."""
    global _writer_pair_checked
    if _writer_pair_checked:
        return
    from collective.lancedb.compat import check_installed
    from collective.lancedb.store import read_binding

    binding = read_binding(root)
    if binding is None or binding.lancedb is None or binding.pylance is None:
        return
    _writer_pair_checked = True
    own = check_installed()
    if (binding.lancedb, binding.pylance) != (own.lancedb, own.pylance):
        logger.warning(
            "the writer uses lancedb %s and pylance %s; this process has "
            "lancedb %s and pylance %s",
            binding.lancedb,
            binding.pylance,
            own.lancedb,
            own.pylance,
        )
