"""The seam between the build marker and the outbox's build.

The worker's session calls these functions inside its tick's transaction,
so a marker change and the outbox change it goes with commit together or
not at all. This module holds the one call that asks the outbox for a
build.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from collective.lancedb.catalog import build_state
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.indexing.events import IBuildFinished
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.site import site_id_of

logger = logging.getLogger(__name__)


_US = 1_000_000


def _now() -> int:
    """Epoch seconds, the unit of the marker's times."""
    return int(time.time())


def _now_us() -> int:
    """Epoch microseconds, the unit of the outbox's times."""
    return int(time.time() * _US)


def purge_page_cache(site: Any) -> None:
    """Forget the pages plone.app.caching kept in its RAM cache.

    Pages served while the index was not ready (empty, with a notice) may
    be kept there; when the index becomes ready they must not be served
    again. Only the page cache of this process is purged. Nothing happens
    on a site without plone.app.caching or with caching off.
    """
    try:
        from plone.app.caching.operations.utils import PAGE_CACHE_KEY
        from plone.caching.interfaces import ICacheSettings
        from zope.component import queryUtility
        from zope.ramcache.interfaces.ram import IRAMCache
    except ImportError:
        return
    registry = getattr(site, "portal_registry", None)
    if registry is None:
        return
    settings = registry.forInterface(ICacheSettings, check=False)
    if not getattr(settings, "enabled", False):
        return
    cache = queryUtility(IRAMCache)
    if cache is not None:
        cache.invalidate(PAGE_CACHE_KEY)


def _save_ready(site: Any, marker: Marker) -> None:
    build_store.save(site, marker)
    purge_page_cache(site)


def sync_build_state(site: Any, outbox: Outbox, *, now_us: int) -> Marker | None:
    """Called at the start of each of the site's ticks, in its transaction:
    start a build the marker asks for, and repair a marker left building by
    a build that ended. ``now_us`` is in epoch microseconds, the outbox's unit;
    the marker keeps seconds."""
    marker = build_store.load(site)
    if not isinstance(marker, Marker):
        # Not installed here, or a marker that cannot be read.
        return None
    if marker.state == NOT_BUILT:
        # In the same transaction as the marker: if the tick does not
        # commit, both are undone and the next tick asks again. A build
        # already running (asked by a reset) is left as it is.
        outbox.request_build(now=now_us)
        marker = build_state.building(marker, now=now_us // _US)
        build_store.save(site, marker)
    elif marker.state == BUILDING and outbox.build_progress() is None:
        # The build's record is gone: it finished. A failed build keeps its
        # record, so a failure never turns into ready here.
        marker = build_state.ready(marker, now=now_us // _US)
        _save_ready(site, marker)
    return marker


def on_build_finished(event: IBuildFinished) -> None:
    """Subscriber of ``BuildFinished``: the site's marker becomes ready, in
    the tick's transaction."""
    from zope.component.hooks import getSite

    site = getSite()
    if site is None or site_id_of(site) != event.site_id:
        logger.warning("a build finished for a site that is not the current one")
        return
    marker = build_store.load(site)
    if not isinstance(marker, Marker) or marker.state != BUILDING:
        return
    marker = build_state.ready(marker, now=_now())
    _save_ready(site, marker)
    started = marker.started if marker.started is not None else marker.finished
    logger.info(
        "full-text index of %s built in %s s",
        event.site_id,
        (marker.finished or 0) - (started or 0),
    )


def mark_failed(site: Any, *, reason: str, now: int) -> None:
    """The build cannot go on. Only a building marker becomes failed: a
    ready site keeps answering with the rows it has."""
    marker = build_store.load(site)
    if isinstance(marker, Marker) and marker.state == BUILDING:
        build_store.save(site, build_state.failed(marker, reason=reason, now=now))


def mark_table_created(site: Any) -> None:
    marker = build_store.load(site)
    if isinstance(marker, Marker) and not marker.table_created:
        build_store.save(site, build_state.created_table(marker))


def mark_ready(site: Any, *, now: int) -> Marker:
    """An administrator declares the index ready (the status page calls it).

    Refused while the table is being rebuilt from empty, and without a
    table unless the catalog is empty.
    """
    from collective.lancedb.catalog.gate import fresh_pending
    from collective.lancedb.catalog.gate import table_present

    if fresh_pending(site):
        raise build_state.Refused("the table is being rebuilt from empty")
    marker = build_store.load(site)
    if marker is None:
        marker = build_state.initial()
    result = build_state.manual_ready(
        marker,
        has_table=table_present(site),
        catalog_empty=build_store.catalog_empty(site),
        now=now,
    )
    _save_ready(site, result)
    logger.warning(
        "the full-text index of %s was marked ready by hand", site_id_of(site)
    )
    return result


def reset(site: Any, *, now: int | None = None) -> None:
    """Start the build over: the one place that does. ``now`` is in epoch
    microseconds (the outbox's unit), the current time when omitted.

    The marker goes back to not built and the outbox's build record is made
    again from the start, in the same transaction. Resetting the marker
    alone would let a running build go on from the middle of its cursor.
    """
    marker = build_store.load(site)
    if marker is None:
        return
    build_store.save(site, build_state.reset(marker))
    outbox = get_outbox(site)
    if outbox is not None:
        outbox.request_build(now=_now_us() if now is None else now, restart=True)
