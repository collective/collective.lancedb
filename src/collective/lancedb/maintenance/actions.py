"""The actions of the status page, as a table.

Each action has a name, whether it needs a confirmation, and where it
runs: in the request (it writes the ZODB only) or in the worker (the
request only records that it was asked for). The page reads this table
and holds no branch of its own. Nothing here writes to LanceDB: only the
worker does.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType
from typing import Any
from typing import Literal

from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import requests

_US = 1_000_000

Runs = Literal["request", "worker"]


class UnknownAction(ValueError):
    """Not an action of the table."""


class ActionRefused(Exception):
    """The action cannot run now; the message says why."""


@dataclass(frozen=True)
class Action:
    name: str
    title: str
    confirm: bool
    runs: Runs
    #: Runs it (request) or records the request (worker); returns a message.
    runner: Callable[[Any, float], str]
    #: Shown next to the confirmation: what the action costs.
    note: str = ""
    #: For an action the worker only schedules: the status items that show
    #: whether it succeeded.
    outcome_in: str = ""
    #: The action's own words for the details of its results.
    result_words: Mapping[str, str] = field(default_factory=dict)


#: When Build the vectors again is over, as the status page shows it.
REBUILT_WHEN = (
    "the vectors are built when vector.state is ready and vector.pending "
    "is 0 (look at vector.failed too)"
)


def _outbox(site: Any) -> Any:
    from collective.lancedb.indexing.outbox import get_outbox

    outbox = get_outbox(site)
    if outbox is None:
        raise ActionRefused("the add-on is not installed in this site")
    return outbox


def _ask(name: str) -> Callable[[Any, float], str]:
    def run(site: Any, now: float) -> str:
        requests.request(site, name, now=now)
        return "asked; the indexing worker runs it on its next round"

    return run


def _reindex_all(site: Any, now: float) -> str:
    if not _outbox(site).request_build(now=int(now * _US)):
        return "a build is already running"
    return "every document will be indexed again"


def _build_restart(site: Any, now: float) -> str:
    """A new table, built from empty; the old ones are kept until dropped."""
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.catalog import build

    seq = manifest.record_restart(site)
    build.reset(site, now=int(now * _US))
    rebuild = IAnnotations(site).get(manifest.REBUILD_KEY)
    if rebuild:
        rebuild.clear()
    return f"the index is built again from empty, in table {seq}"


def _mark_ready(site: Any, now: float) -> str:
    from collective.lancedb.catalog import build
    from collective.lancedb.catalog.build_state import Refused

    try:
        build.mark_ready(site, now=int(now))
    except Refused as exc:
        raise ActionRefused(str(exc)) from exc
    return "the index is marked ready"


def _requeue_dead(site: Any, now: float) -> str:
    count = _outbox(site).requeue_dead(now=int(now * _US), limit=1000)
    return f"{count} failed jobs are queued again"


#: The site lacks the records of its tables (made by the profile).
RECORDS_MISSING = "apply the profile of collective.lancedb again"
#: The record of the tables is there but cannot be read (manifest_broken).
RECORD_BROKEN = (
    "the record of the site's tables cannot be read; see the warning manifest_broken"
)

_REFUSALS = {
    "role_none": "this process has the role none",
    "not_ready": "the index is not built yet",
    "fresh_pending": "the index is being built again from empty",
    "schema_mismatch": "the table cannot be copied: build the index again from empty",
    "no_rebuild": "no rebuild was started",
    "no_previous": "there is no previous table",
    "rebuild_in_progress": "a rebuild was started: discard it first",
    "previous_table_missing": "the previous table no longer exists",
    "build_running": ("the index is being built: go back once the build is done"),
}


def _refused(exc: Exception) -> ActionRefused:
    reason = getattr(exc, "reason", "")
    return ActionRefused(_REFUSALS.get(reason, reason))


def _rebuild_start(site: Any, now: float) -> str:
    from collective.lancedb.maintenance import rebuild

    try:
        seq = rebuild.start(site, now=now)
    except rebuild.RebuildInProgress:
        raise ActionRefused(
            "a rebuild was started already (discard a failed one first)"
        ) from None
    except rebuild.RebuildRefused as exc:
        raise _refused(exc) from None
    return f"the index is copied into table {seq}; edits are written after the switch"


def _rebuild_discard(site: Any, now: float) -> str:
    from collective.lancedb.maintenance import rebuild

    try:
        rebuild.discard(site, now=now)
    except rebuild.RebuildRefused as exc:
        raise _refused(exc) from None
    return "the rebuild is discarded; its table is no longer used"


def _rollback(site: Any, now: float) -> str:
    from collective.lancedb.backend.errors import BackendError
    from collective.lancedb.backend.shared import get_backend
    from collective.lancedb.indexing.state import ensure_writer_state
    from collective.lancedb.maintenance import rebuild

    try:
        # Refusals the ZODB answers come first: they need no backend.
        rebuild.check_rollback(site)
        backend = get_backend(site._p_jar.root())
        seq = rebuild.rollback(site, backend, ensure_writer_state(site), now=now)
    except rebuild.RebuildRefused as exc:
        raise _refused(exc) from None
    except BackendError as exc:
        raise ActionRefused(
            f"the tables cannot be read ({type(exc).__name__})"
        ) from None
    return (
        f"table {seq} answers again; it lacks the edits made since the switch: "
        "index every document again"
    )


def _vector_retry_failed(site: Any, now: float) -> str:
    """Documents set aside after failed embeddings wait again (ZODB only)."""
    from collective.lancedb.vector.vectorize import retry_failed

    count = retry_failed(site)
    return f"{count} documents set aside will be embedded again"


#: What to do when binding the store again is refused.
_STORE_REFUSALS = {
    "not_writer": "run it in a process with the role writer",
    "no_worker": ("this process has no indexing worker: run it in the writer process"),
    "store_ok": "the directory already matches the record: nothing to adopt",
    "lease_held": (
        "another process holds the lease: if it writes normally, act there;"
        " if that process was stopped, wait until its lease expires"
        " (60 seconds by default) and press again"
    ),
    "worker_blocked": (
        "the worker of this process is stopped for another reason"
        " (worker.blocked_reason): remove what stops the worker first"
    ),
    "not_bound": "the directory could not be adopted: bind a new store instead",
    "conflict": "another write came in between: press again",
}


def _recover_store(mode: str) -> Callable[[Any, float], str]:
    def run(site: Any, now: float) -> str:
        from collective.lancedb.config import current_settings
        from collective.lancedb.indexing import plone as plone_session
        from collective.lancedb.store import StoreBindRefused

        try:
            # It commits on its own: the lease first, then the binding.
            binding = plone_session.recover_store(
                site, site._p_jar.db(), current_settings(), mode=mode
            )
        except StoreBindRefused as exc:
            raise ActionRefused(_STORE_REFUSALS.get(exc.reason, exc.reason)) from None
        return f"bound to the store {binding.store_id}"

    return run


def _drop_previous(site: Any, now: float) -> str:
    found = manifest.read(site)
    if found is None or found.previous == 0:
        raise ActionRefused("there is no previous table")
    manifest.drop_previous_record(site)
    return "the previous table is no longer kept for a rollback"


ACTIONS: Mapping[str, Action] = MappingProxyType(
    {
        action.name: action
        for action in (
            Action(
                "optimize",
                "Optimize the table",
                False,
                "worker",
                _ask("optimize"),
                outcome_in="unindexed_rows, index_segments and published",
            ),
            Action(
                "scan_duplicates",
                "Look for duplicated rows",
                False,
                "worker",
                _ask("scan_duplicates"),
                outcome_in="worker.last_duplicate_scan",
            ),
            Action(
                "drop_unused",
                "Delete tables no longer used",
                True,
                "worker",
                _ask("drop_unused"),
            ),
            Action(
                "reindex_all",
                "Index every document again",
                True,
                "request",
                _reindex_all,
            ),
            Action(
                "build_restart",
                "Build the index again from empty",
                True,
                "request",
                _build_restart,
            ),
            Action("mark_ready", "Mark the index ready", True, "request", _mark_ready),
            Action(
                "requeue_dead", "Retry failed jobs", False, "request", _requeue_dead
            ),
            Action(
                "rebuild_start",
                "Rebuild the index into a new table",
                True,
                "request",
                _rebuild_start,
                note=(
                    "Saved documents, deletions and permission changes are"
                    " not written to the index until the switch to the new"
                    " table: they wait in the queue."
                ),
            ),
            Action(
                "rebuild_discard",
                "Discard the rebuild",
                False,
                "request",
                _rebuild_discard,
            ),
            Action(
                "rollback",
                "Go back to the previous table",
                True,
                "request",
                _rollback,
                note=(
                    "The previous table lacks the edits made since the switch:"
                    " use Index every document again afterwards."
                ),
            ),
            Action(
                "vector_rebuild",
                "Build the vectors again",
                True,
                "worker",
                _ask("vector_rebuild"),
                note=(
                    "Every document is embedded again: vector and hybrid"
                    " searches answer chunks_not_built until it is done."
                ),
                outcome_in="vector.state, vector.pending and vector.failed",
                # Neither step's result is the end of the work: the first
                # records the request, the second empties the table.
                result_words={
                    requests.SCHEDULED: "received; " + REBUILT_WHEN,
                    requests.DONE: "the chunks table was emptied; " + REBUILT_WHEN,
                },
            ),
            Action(
                "vector_index",
                "Build the vector index",
                True,
                "worker",
                _ask("vector_index"),
                note=(
                    "Makes the approximate index of the vectors (a chunks"
                    " table of 30,000 rows or more), or makes it again. The"
                    " worker writes nothing else meanwhile: press it when few"
                    " documents are edited."
                ),
                outcome_in="vector.index",
            ),
            Action(
                "vector_retry_failed",
                "Retry failed embeddings",
                False,
                "request",
                _vector_retry_failed,
            ),
            Action(
                "store_rebind_new",
                "Bind a new store",
                True,
                "request",
                _recover_store("new"),
                note=(
                    "The directory gets a new, empty store: every site's"
                    " index is built again from the beginning, and searches"
                    " answer not_built until each build ends. The tables now"
                    " in the directory are no longer used."
                ),
            ),
            Action(
                "store_adopt",
                "Adopt the directory",
                True,
                "request",
                _recover_store("adopt"),
                note=(
                    "The directory is recorded as the store: the tables in"
                    " the directory are used as they are, and nothing is"
                    " built again. Only when they are the right tables."
                ),
            ),
            Action(
                "drop_previous",
                "Stop keeping the previous table",
                True,
                "request",
                _drop_previous,
            ),
        )
    }
)
#: The actions the worker runs; the worker takes these names only.
WORKER_ACTIONS = frozenset(name for name, a in ACTIONS.items() if a.runs == "worker")
#: Actions not offered yet (their module is not there yet).
LATER: tuple[str, ...] = ()


def get(name: str) -> Action:
    try:
        return ACTIONS[name]
    except (KeyError, TypeError):
        raise UnknownAction(name) from None


def run(site: Any, name: str, *, now: float | None = None) -> str:
    """Run ``name`` (permission, CSRF and confirmation are the caller's)."""
    action = get(name)
    try:
        return action.runner(site, time.time() if now is None else now)
    except manifest.ManifestMissing:
        # Made at install; a site installed before they existed lacks them.
        raise ActionRefused(RECORDS_MISSING) from None
    except manifest.ManifestBroken:
        raise ActionRefused(RECORD_BROKEN) from None
