"""Reconciliation of the documents table with the current versions.

A row a search may use carries the document's current body version. A
row can be left without it with no work queued to fix it: an undo, a
backup restored, a rollback to an older table, a write lost with a tick
that was cut short. On a period, the worker goes through the catalog's
uids a range at a time and queues an ordinary upsert for every document
that has no live row of its current version and contract. It deletes
nothing; the build's end removes the rows of documents that are gone.

It brings documents back; it is not what keeps old text out of a search,
which every search does itself (``security.current``), also while no pass
runs. Documents with work waiting are left to that work, and documents
whose job failed for good are left alone: their text could not be read,
and trying it again every pass would fail the same way.

One range per tick, in a short transaction of its own after the tick's:
the work queued and the cursor's move commit together, so an abort reads
the range again and loses nothing. Every read is bounded: the catalog
gives ``page`` uids, and their rows are read up to ``2 * page`` rows; a
range whose rows fill that limit queues all of its uids (the write
repairs duplicated rows).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from collective.lancedb.security.current import current_versions

#: Catalog uids per range.
RECONCILE_PAGE = 200
#: Seconds from the end of a pass to the start of the next one.
RECONCILE_INTERVAL = 3600.0


@dataclass(frozen=True)
class Step:
    #: A range was looked at (False: no pass is due).
    ran: bool
    queued: int = 0
    #: The range's rows filled the read's limit.
    cut: bool = False
    #: This step ended a pass.
    finished: bool = False


def due(outbox: Any, now: float, interval: float) -> bool:
    """Whether a range is to be read now: a pass is under way, or the last
    one ended at least ``interval`` seconds ago (or there was none). Never
    while a build runs: it writes every document, and the work a pass would
    queue would take the build's place in the ticks. A build stopped by an
    error waits for a person, and the passes go on meanwhile."""
    build = outbox.build
    if build is not None and build.get("error") is None:
        return False
    if outbox.reconcile_cursor is not None:
        return True
    ended = outbox.reconcile_ended_at
    return ended is None or now - ended >= interval


def step(
    session: Any,
    backend: Any,
    *,
    now: float,
    page: int = RECONCILE_PAGE,
    interval: float = RECONCILE_INTERVAL,
) -> Step:
    """Read one range and queue the work it finds; the caller commits."""
    outbox = session.outbox
    if not due(outbox, now, interval):
        return Step(ran=False)
    cursor = outbox.reconcile_cursor
    if cursor is None:
        outbox.reconcile_started_at = now
        outbox.reconcile_seen = 0
        outbox.reconcile_queued_in_pass = 0
        outbox.reconcile_cut_in_pass = 0
    uids = session.build_uids(cursor, page)
    if not uids:
        _finish(session, backend, now)
        return Step(ran=True, finished=True)
    current = current_versions(session.site)
    keys = backend.document_keys(session.table, session.site_id, uids, limit=2 * page)
    if keys.cut:
        missing = list(uids)
    else:
        good = {
            row.uid
            for row in keys.rows
            if not row.is_deleted
            and current.accepts(row.uid, row.body_version, row.body_contract)
        }
        missing = [uid for uid in uids if uid not in good]
    queued = 0
    stamp = int(now * 1_000_000)
    for uid in _without_work(outbox, missing):
        outbox.add(uid, "upsert", now=stamp)
        queued += 1
    outbox.reconcile_cursor = uids[-1]
    outbox.reconcile_seen += len(uids)
    outbox.reconcile_queued_in_pass += queued
    outbox.reconcile_cut_in_pass += int(keys.cut)
    return Step(ran=True, queued=queued, cut=keys.cut)


def _without_work(outbox: Any, uids: Iterable[str]) -> list[str]:
    """``uids`` that have neither pending work (it writes them anyway) nor
    failed body work (that waits for Retry failed jobs)."""
    return [
        uid
        for uid in uids
        if uid not in outbox.dead_by_uid and not outbox.has_pending_work(uid)
    ]


def _finish(session: Any, backend: Any, now: float) -> None:
    outbox = session.outbox
    outbox.reconcile_cursor = None
    outbox.reconcile_ended_at = now
    seen = int(outbox.reconcile_seen)
    # Rough figures for the status page, once a pass: the net difference
    # between the live rows (or the versions) and the catalog's documents.
    # Orphans and duplicates add to it, missing rows take from it, so
    # they can cancel out: zero does not mean that nothing is out of
    # place.
    try:
        live = backend.count_live_rows(session.table, session.site_id)
    except Exception:
        live = None
    versions = outbox.body_versions
    outbox.reconcile_last_pass = {
        "ended_at": now,
        "started_at": outbox.reconcile_started_at,
        "documents": seen,
        "queued": int(outbox.reconcile_queued_in_pass),
        "cut_ranges": int(outbox.reconcile_cut_in_pass),
        "rows_beyond_catalog": None if live is None else max(live - seen, 0),
        "versions_beyond_catalog": (
            None if versions is None else max(len(versions) - seen, 0)
        ),
    }
