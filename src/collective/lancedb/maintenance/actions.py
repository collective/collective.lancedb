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
            Action("optimize", "Optimize the table", False, "worker", _ask("optimize")),
            Action(
                "scan_duplicates",
                "Look for duplicated rows",
                False,
                "worker",
                _ask("scan_duplicates"),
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
#: Actions not offered yet: deleting unused tables, until the worker runs it
#: (a button that asks for something nobody runs is not shown), and those of
#: the rebuild, added with it.
LATER = (
    "drop_unused",
    "rebuild_start",
    "rebuild_discard",
    "rollback",
)
#: The runner of an action the worker runs, for when it is offered.
ask_worker = _ask


def get(name: str) -> Action:
    try:
        return ACTIONS[name]
    except (KeyError, TypeError):
        raise UnknownAction(name) from None


def run(site: Any, name: str, *, now: float | None = None) -> str:
    """Run ``name`` (permission, CSRF and confirmation are the caller's)."""
    action = get(name)
    return action.runner(site, time.time() if now is None else now)
