"""The one check every search path passes before it reads LanceDB.

The index, the REST search service's text reads and the later vector
search all take their backend from ``search_gate`` only. Until the site's
build marker is ready, every path answers nothing with ``not_built``, so the
answer does not depend on the entrance.

The marker is checked outside, the backend is opened inside: a site that is
not ready never opens LanceDB.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.pagecache import note_marker_state
from collective.lancedb.config import Role
from collective.lancedb.config import current_settings
from collective.lancedb.maintenance import manifest
from collective.lancedb.site import SearchHandle
from collective.lancedb.site import open_for_search
from collective.lancedb.site import site_id_of

STALE = "stale"


@dataclass(frozen=True)
class Gate:
    """``handle`` (a ``SearchHandle``: backend, table, site id, freshness)
    is set when ``reason`` is ``None`` and the table exists. ``empty`` is a
    site created without content: nothing to search, nothing to report."""

    handle: SearchHandle | None
    reason: str | None
    #: The answer is given, and this is reported with it (stale_index).
    notice: str | None = None
    empty: bool = False


def search_gate(site: Any | None) -> Gate:
    if site is None:
        return Gate(None, reasons.LANCE_UNAVAILABLE)
    if current_settings().role is Role.NONE:
        return Gate(None, reasons.ROLE_NONE)
    try:
        marker = build_store.load(site)
    except ConflictError:
        raise
    except Exception:
        return Gate(None, reasons.LANCE_UNAVAILABLE)
    note_marker_state(
        site_id_of(site), marker.state if isinstance(marker, Marker) else None
    )
    if marker is None:
        return Gate(None, reasons.NOT_BUILT)
    if not isinstance(marker, Marker):
        return Gate(None, reasons.LANCE_UNAVAILABLE)
    if marker.state in (NOT_BUILT, BUILDING):
        return Gate(None, reasons.NOT_BUILT)
    if marker.state == FAILED:
        return Gate(None, reasons.BUILD_FAILED)
    try:
        # Ready, but the table is being rebuilt from empty: do not read it,
        # even if the marker was set ready by hand.
        if fresh_pending(site):
            return Gate(None, reasons.NOT_BUILT)
        # A table whose columns differ from the code's cannot be read.
        if columns_differ(site):
            return Gate(None, reasons.MANIFEST_MISMATCH)
    except ConflictError:
        raise
    except Exception as exc:
        return Gate(None, reasons.reason_for_error(exc))
    try:
        handle = _open_for_search(site)
        exists = handle.backend.table_exists(handle.table)
    except ConflictError:
        raise
    except TableMissing:
        handle, exists = None, False
    except Exception as exc:
        return Gate(None, reasons.reason_for_error(exc))
    if handle is None or not exists:
        if not marker.table_created and build_store.catalog_empty(site):
            return Gate(None, None, empty=True)
        # A Data.fs restored without its table, a reader's wrong mount, a
        # lost directory: not a normal empty site.
        return Gate(None, reasons.LANCE_UNAVAILABLE)
    notice = reasons.STALE_INDEX if handle.freshness.state == STALE else None
    return Gate(handle, None, notice)


def table_present(site: Any) -> bool:
    """Whether the site's table exists, for an administrator's check; any
    backend error counts as no table."""
    try:
        handle = _open_for_search(site)
        return bool(handle.backend.table_exists(handle.table))
    except ConflictError:
        raise
    except Exception:
        return False


def fresh_pending(site: Any) -> bool:
    """Whether the site's manifest says the table is being rebuilt from
    empty. A site without a manifest is not; a broken one raises."""
    return manifest.fresh_pending(site)


def columns_differ(site: Any) -> bool:
    """Whether the active table's columns or schema differ from the code's.

    The one exception is a table of the version before the dates, which
    is read as it is (``manifest.columns_migratable``). The code's versions
    are computed once per process. A table without a
    record (installed before the manifest, or never built) is read.
    """
    record = manifest.read(site)
    drift = manifest.check_drift(record, manifest.current_versions())
    if drift.kind == "columns" and manifest.columns_migratable(site):
        # A table of the version before the dates: read without them.
        return False
    return drift.kind in ("columns", "schema")


def _open_for_search(site: Any) -> SearchHandle:
    """The search path's entrance to the backend; it also takes in newer
    versions for readers."""
    return open_for_search(site)
