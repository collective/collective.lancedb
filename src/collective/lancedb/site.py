"""A Plone site's id for LanceDB, its table, and the way searches reach it."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from collective.lancedb.backend.freshness import Freshness
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import documents_table_name


def site_id_of(site: Any) -> str:
    """The site's physical path joined with ``/`` (``/Plone``)."""
    return "/".join(site.getPhysicalPath())


def active_table(site: Any) -> TableName:
    """The table searches and writes use for ``site``."""
    return documents_table_name(site_id_of(site))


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

    backend = get_backend(site._p_jar.root())
    table = active_table(site)
    state = get_writer_state(site)
    published = None if state is None else state.published()
    freshness = freshness_tracker().ensure_fresh(
        backend, table, published, now=time.time() if now is None else now
    )
    return SearchHandle(backend, table, site_id_of(site), freshness)
