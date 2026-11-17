"""A Plone site's id for LanceDB, and the table that holds its documents."""

from __future__ import annotations

from typing import Any

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import documents_table_name


def site_id_of(site: Any) -> str:
    """The site's physical path joined with ``/`` (``/Plone``)."""
    return "/".join(site.getPhysicalPath())


def active_table(site: Any) -> TableName:
    """The table searches and writes use for ``site``."""
    return documents_table_name(site_id_of(site))
