"""Rebuilding the documents table: copy the active table into a new one,
check the copy, and switch.

While a rebuild runs, the worker takes no work from the outbox for the site
(``manifest.writes_held`` says ``rebuild``): the active table does not
change, so one pass in uid order copies it. Edits wait in the outbox and
flow into the new table after the switch.

``start``, ``discard`` and ``rollback`` run in a request and write the ZODB
only. ``advance`` runs in the worker, inside the transaction it begins
after the tick's commit (the session's ``after_commit``): it neither
commits nor aborts, and each call does one step and records its progress
in that transaction:

1. make the new table (dropping a leftover of the same name first);
2. copy one chunk of rows, or maintain the new table every
   ``OPTIMIZE_EVERY`` rows;
3. when everything is copied: maintain the new table, check that it holds
   every (uid, generation) of the active table and nothing unindexed, and
   switch.

A failed rebuild stops: ``advance`` does nothing more, writes are no longer
held, and the administrator discards it and starts again.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import MutableMapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from typing import Any

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance.manifest import unused_tables
from collective.lancedb.site import site_id_of

__all__ = [
    "COPY_CHUNK",
    "OPTIMIZE_EVERY",
    "RebuildInProgress",
    "RebuildProgress",
    "RebuildRefused",
    "advance",
    "check_rollback",
    "discard",
    "rollback",
    "start",
    "unused_tables",
]

#: Rows copied by one ``apply``.
COPY_CHUNK = 500
#: The new table is maintained each time this many rows were copied since.
OPTIMIZE_EVERY = 5_000

#: Nobody reads the new table before the switch: old versions go at once.
_BUILD_POLICY = MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)

# Why a rebuild failed (fixed names, never an exception's message).
BUILD_TABLE_IN_USE = "build_table_in_use"
MAINTENANCE_FAILED = "maintenance_failed"
UNINDEXED_ROWS = "unindexed_rows"
ROWS_DIFFER = "rows_differ"


class RebuildInProgress(Exception):
    """A rebuild was started already (it may have failed: discard it)."""


class RebuildRefused(Exception):
    """The rebuild or the rollback cannot start; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RebuildProgress:
    copied: int
    switched: bool
    #: "" when the rebuild has not failed.
    failed_reason: str
    #: This call recorded a step (a table made, rows copied, a maintenance,
    #: the switch or a failure). False when it waited for the lease or had
    #: nothing to do: the worker need not hurry to the next round.
    progressed: bool = False


_NOTHING = RebuildProgress(copied=0, switched=False, failed_reason="")


def _record(site: Any) -> MutableMapping[str, Any]:
    from zope.annotation.interfaces import IAnnotations

    stored = IAnnotations(site).get(manifest.REBUILD_KEY)
    if stored is None:
        raise manifest.ManifestMissing(manifest.REBUILD_KEY)
    found: MutableMapping[str, Any] = stored
    return found


#: The outcomes kept under ``manifest.REBUILD_LAST_KEY``.
SWITCHED = "switched"
FAILED = "failed"
DISCARDED = "discarded"


def _note_last(
    site: Any, outcome: str, *, seq: Any, now: float, reason: str = ""
) -> None:
    """Keep the last outcome of a rebuild, one only: the rebuild's own
    record is cleared by the switch and by a discard."""
    from persistent.mapping import PersistentMapping
    from zope.annotation.interfaces import IAnnotations

    IAnnotations(site)[manifest.REBUILD_LAST_KEY] = PersistentMapping(
        {"outcome": outcome, "at": now, "seq": seq, "reason": reason}
    )


def last_outcome(site: Any) -> dict[str, Any] | None:
    from zope.annotation.interfaces import IAnnotations

    found = IAnnotations(site).get(manifest.REBUILD_LAST_KEY)
    return None if not found else dict(found)


def _progress(
    stored: MutableMapping[str, Any], *, progressed: bool = False
) -> RebuildProgress:
    return RebuildProgress(
        copied=int(stored.get("copied", 0)),
        switched=False,
        failed_reason=str(stored.get("failed_reason", "")),
        progressed=progressed,
    )


# -- in a request -----------------------------------------------------------


def start(site: Any, *, now: float) -> int:
    """Mark a rebuild as started and return its table number.

    From this commit on, the worker holds the site's writes; its next
    ``advance`` makes the new table.
    """
    from collective.lancedb.catalog import build_store
    from collective.lancedb.catalog.build_state import READY
    from collective.lancedb.catalog.build_state import Marker
    from collective.lancedb.config import Role
    from collective.lancedb.config import current_settings

    stored = _record(site)
    if stored.get("seq"):
        raise RebuildInProgress(str(stored["seq"]))
    if current_settings().role is Role.NONE:
        raise RebuildRefused("role_none")
    marker = build_store.load(site)
    if not isinstance(marker, Marker) or marker.state != READY:
        raise RebuildRefused("not_ready")
    if manifest.fresh_pending(site):
        raise RebuildRefused("fresh_pending")
    # A new table cannot be copied from one with other source columns.
    drift = manifest.check_drift(manifest.read(site), manifest.current_versions())
    if drift.kind == "schema":
        raise RebuildRefused("schema_mismatch")
    seq = manifest.allocate_seq(site)
    stored.clear()
    stored.update(
        {
            "seq": seq,
            "started_at": now,
            "cursor": None,
            "copied": 0,
            "since_optimize": 0,
            "table_ready": False,
            "copied_all": False,
            "failed_reason": "",
        }
    )
    return seq


def discard(site: Any, *, now: float) -> None:
    """Forget the rebuild. Its table is unused from now on and goes with
    the action that deletes unused tables."""
    stored = _record(site)
    seq = stored.get("seq")
    if not seq:
        raise RebuildRefused("no_rebuild")
    stored.clear()
    _note_last(site, DISCARDED, seq=seq, now=now)


def check_rollback(site: Any) -> None:
    """The refusals of ``rollback`` that the ZODB alone answers."""
    record = manifest.read(site)
    if record is None or record.previous == 0:
        raise RebuildRefused("no_previous")
    if _record(site).get("seq"):
        raise RebuildRefused("rebuild_in_progress")
    outbox = _outbox(site)
    progress = outbox.build_progress()
    if progress is not None and progress.error is None:
        # Its rows so far went to the other table: the table taken back
        # would lack them while the build counts them as written. Wait for
        # it, then go back.
        raise RebuildRefused("build_running")


def _outbox(site: Any) -> Any:
    from collective.lancedb.indexing.outbox import get_outbox

    outbox = get_outbox(site)
    if outbox is None:
        raise manifest.ManifestMissing("the outbox is made at install")
    return outbox


def rollback(site: Any, backend: Any, state: Any, *, now: float) -> int:
    """Make the previous table the active one again; returns its number.

    The table taken back did not receive the edits made since the switch:
    every document must be indexed again afterwards (not started here).
    The version published is the one this process's handle has open; a
    reader's may be a little old, which the next write corrects.
    """
    check_rollback(site)
    record = manifest.read(site)
    assert record is not None
    previous = manifest.previous_table(site)
    if previous is None or not backend.table_exists(previous):
        raise RebuildRefused("previous_table_missing")
    # Read before anything is written: a refusal leaves the switch as it
    # was, and the transaction it is in may still be committed.
    version = backend.version(previous)
    manifest.record_rollback(site, now=now)
    state.publish(previous, version, now=now)
    # The rows went back to older generations: what was derived from the
    # newer ones (the chunks of vector search) is checked against them again.
    # A row of a document edited since the switch holds an older body
    # version than the document's: no search uses it (see ``security.current``), and the
    # periodic reconciliation writes it again.
    state.bump_epoch()
    return record.previous


# -- in the worker ----------------------------------------------------------


def advance(
    site: Any,
    backend: Any,
    state: Any,
    *,
    now: float,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[Any]],
) -> RebuildProgress:
    """One step of the rebuild, recorded in the caller's transaction.

    Nothing is written when the lease is short (``lease_ok``) or the
    keepalive was lost or ran out: the next tick holding the lease starts
    the step again. A backend error fails the rebuild with the error's type
    as the reason; a ConflictError goes up to the worker.
    """
    stored = _record(site)
    seq = stored.get("seq")
    if not seq:
        return _NOTHING
    if stored.get("failed_reason"):
        return _progress(stored)
    progress = _step(site, stored, seq, backend, state, now, lease_ok, keepalive)
    # In the step's transaction: the outcome and the record commit together.
    if progress.switched:
        _note_last(site, SWITCHED, seq=seq, now=now)
    elif progress.failed_reason:
        _note_last(site, FAILED, seq=seq, now=now, reason=progress.failed_reason)
    return progress


def _step(
    site: Any,
    stored: MutableMapping[str, Any],
    seq: Any,
    backend: Any,
    state: Any,
    now: float,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[Any]],
) -> RebuildProgress:
    site_id = site_id_of(site)
    build = documents_table_name(site_id, seq)
    active = manifest.active_table(site)
    try:
        if not stored.get("table_ready"):
            return _make_table(site, stored, backend, build, active, lease_ok)
        if not stored.get("copied_all"):
            if stored.get("since_optimize", 0) >= OPTIMIZE_EVERY:
                return _maintain_midway(stored, backend, build, keepalive)
            return _copy_chunk(stored, backend, site_id, build, active, now, lease_ok)
        return _check_and_switch(
            site,
            stored,
            backend,
            state,
            site_id,
            seq,
            build,
            active,
            now,
            lease_ok,
            keepalive,
        )
    except BackendError as exc:
        return _fail(stored, type(exc).__name__)


def _fail(stored: MutableMapping[str, Any], reason: str) -> RebuildProgress:
    stored["failed_reason"] = reason
    return _progress(stored, progressed=True)


def _make_table(
    site: Any,
    stored: MutableMapping[str, Any],
    backend: Any,
    build: Any,
    active: Any,
    lease_ok: Callable[[], bool],
) -> RebuildProgress:
    # A wrong number must never cost the table that answers searches, nor
    # the one a rollback goes back to.
    if build == active or build == manifest.previous_table(site):
        return _fail(stored, BUILD_TABLE_IN_USE)
    if not lease_ok():
        return _progress(stored)
    # A leftover of the same name could hold the right count of rows but
    # old ones: start from empty.
    backend.drop_table(build)
    backend.ensure_table(build)
    stored["table_ready"] = True
    return _progress(stored, progressed=True)


def _copy_chunk(
    stored: MutableMapping[str, Any],
    backend: Any,
    site_id: str,
    build: Any,
    active: Any,
    now: float,
    lease_ok: Callable[[], bool],
) -> RebuildProgress:
    records = backend.read_records(
        active, site_id, after_uid=stored.get("cursor"), limit=COPY_CHUNK
    )
    if not records:
        stored["copied_all"] = True
        return _progress(stored, progressed=True)
    if not lease_ok():
        return _progress(stored)
    backend.apply(
        build,
        WriteBatch(upserts=tuple(records), indexed_at=datetime.fromtimestamp(now, UTC)),
    )
    stored["cursor"] = records[-1].uid
    stored["copied"] = int(stored.get("copied", 0)) + len(records)
    stored["since_optimize"] = int(stored.get("since_optimize", 0)) + len(records)
    return _progress(stored, progressed=True)


def _failed_step(report: MaintenanceReport) -> bool:
    return any(step.error is not None for step in report.steps)


def _maintain_midway(
    stored: MutableMapping[str, Any],
    backend: Any,
    build: Any,
    keepalive: Callable[[], AbstractContextManager[Any]],
) -> RebuildProgress:
    with keepalive() as keep:
        report = backend.maintain(
            build, _BUILD_POLICY, should_continue=keep.may_continue
        )
        if not keep.may_continue():
            return _progress(stored)
    if _failed_step(report):
        return _fail(stored, MAINTENANCE_FAILED)
    if report.interrupted:
        # Not a failure: the next tick maintains again.
        return _progress(stored)
    stored["since_optimize"] = 0
    return _progress(stored, progressed=True)


def _check_and_switch(
    site: Any,
    stored: MutableMapping[str, Any],
    backend: Any,
    state: Any,
    site_id: str,
    seq: int,
    build: Any,
    active: Any,
    now: float,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[Any]],
) -> RebuildProgress:
    with keepalive() as keep:
        report = backend.maintain(
            build, _BUILD_POLICY, should_continue=keep.may_continue
        )
        if not keep.may_continue():
            return _progress(stored)
        if _failed_step(report):
            return _fail(stored, MAINTENANCE_FAILED)
        if report.interrupted:
            return _progress(stored)
        if backend.unindexed_rows(build) != 0:
            return _fail(stored, UNINDEXED_ROWS)
        expected = backend.row_keys(active, site_id)
        if not keep.may_continue():
            return _progress(stored)
        copied = backend.row_keys(build, site_id)
        if not keep.may_continue():
            return _progress(stored)
        # Every (uid, generation), not a count: a lost write and an extra
        # row would leave the count right.
        if copied != expected:
            return _fail(stored, ROWS_DIFFER)
    if not lease_ok():
        # Checked again on the next tick; not a failure.
        return _progress(stored)
    # The switch: one small transaction (the caller's) with the new active
    # table, the end of the rebuild and the version readers follow.
    copied_rows = int(stored.get("copied", 0))
    manifest.record_switch(site, seq, now=now)
    stored.clear()
    state.publish(build, backend.version(build), now=now)
    return RebuildProgress(
        copied=copied_rows, switched=True, failed_reason="", progressed=True
    )
