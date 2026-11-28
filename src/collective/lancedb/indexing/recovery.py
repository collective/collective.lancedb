"""Checks a writer makes when it takes the lease, before writing.

Writes that returned are not forced to disk (``docs/compat/version-spike.md``, S5): a
host that stops can lose versions. The writer compares the table's
version with the version it published in the ZODB; a table behind it lost
writes, and its rows can carry old text with an old ACL. The whole index
is then built again, with ACL-only changes written as upserts until the
build ends, and the epoch moves so readers drop their handles.

Only light reads: a refresh and a version. This module imports neither
Plone nor lancedb.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.indexing.lease import Acquired

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecoveryReport:
    site_id: str
    #: The table is behind the published version: versions were lost.
    rolled_back: bool
    #: The published table is missing or cannot be read.
    table_damaged: bool
    #: An expired lease was taken over.
    took_over: bool
    published_version: int | None
    current_version: int | None


def on_acquire(
    session: Any, backend: LanceBackend, acquired: Acquired, *, now: float
) -> RecoveryReport:
    """Check one site; write what the checks decide in the caller's
    transaction (one per site, committed before the site is written)."""
    # Work a stopped process left marked as under way.
    after_lease_taken = getattr(session, "after_lease_taken", None)
    if after_lease_taken is not None:
        after_lease_taken()
    table = session.table
    published = session.state.published()
    # A published version of another table (after a switch of tables) says
    # nothing about this one.
    compare = published is not None and published.table == table
    current: int | None = None
    damaged = rolled_back = False
    if compare:
        try:
            current = backend.refresh(table)
        except (TableMissing, BackendReadError):
            damaged = True
        else:
            assert published is not None
            rolled_back = current < published.version
    if rolled_back:
        assert current is not None
        logger.warning("the LanceDB table of a site lost versions; it is built again")
        session.outbox.request_build(now=int(now * 1_000_000), restart=True)
        session.state.bump_epoch()
        session.state.publish(table, current, now=now)
    took_over = acquired.previous == "expired"
    return RecoveryReport(
        site_id=session.site_id,
        rolled_back=rolled_back,
        table_damaged=damaged,
        took_over=took_over,
        published_version=None if published is None else published.version,
        current_version=current,
    )
