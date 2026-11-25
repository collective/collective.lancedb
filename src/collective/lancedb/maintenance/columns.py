"""Bringing a documents table of the version before the dates up to date.

The writer holds a site's writes while the record of its table differs
from the code in its columns. For one such difference only, a table of
the version before the dates (``manifest.PREVIOUS_COLUMNS_HASH``), it adds
the two columns to the table in place and then records this version's
columns; the site is written again from the next round. Searches go on
meanwhile (``catalog.gate``).

The table is changed first and the record after, once the table is seen
to have every column: a record that was lost (its transaction aborted)
is written again by the next round, which finds the columns there.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any
from typing import Protocol

from ZODB.POSException import ConflictError

from collective.lancedb.backend.errors import WriteStopped
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.maintenance import manifest

logger = logging.getLogger(__name__)


class _KeepAlive(Protocol):
    def may_continue(self) -> bool: ...


def migrate(
    site: Any,
    backend: LanceBackend,
    table: TableName,
    *,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[_KeepAlive]],
) -> bool | None:
    """Add the dates to ``table`` and record them; True when recorded.

    None when the lease or the keepalive was lost on the way: nothing more
    was begun. False when the table could not be brought up to date (a
    failed write, another shape): writes stay held, and the next round
    tries again from the start.
    """
    if not manifest.columns_migratable(site):
        return False
    if not lease_ok():
        return None
    with keepalive() as keep:

        def may_continue() -> bool:
            return keep.may_continue() and lease_ok()

        try:
            shape = backend.add_document_columns(table, may_continue=may_continue)
        except WriteStopped:
            return None
        except ConflictError:
            raise
        except Exception as exc:
            if not may_continue():
                return None
            logger.warning(
                "the dates could not be added to the documents table %s (%s); "
                "its writes stay held",
                table,
                type(exc).__name__,
            )
            return False
        if not may_continue():
            return None
    if shape != "current":
        logger.warning(
            "the documents table %s has a shape this version does not give "
            "the dates; its writes stay held",
            table,
        )
        return False
    recorded = manifest.record_columns_migrated(site)
    if recorded:
        logger.info("the documents table %s was given the date columns", table)
    return recorded
