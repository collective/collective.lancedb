"""Actions asked for on the status page, waiting for the worker, and their
results.

They live in the site's ``collective.lancedb.requests`` mapping (made at
install), apart from the manifest that every search reads. Values are
built-in types; nested values are replaced, never changed in place, so
that the persistent mapping sees every write.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from collective.lancedb.maintenance.manifest import REQUESTS_KEY
from collective.lancedb.maintenance.manifest import ManifestMissing

PENDING = "pending"
RESULTS = "results"
LAST = "last"

#: The ``detail`` of a result, written by the worker in the tick that takes
#: the request: received and scheduled, not run by this version, or a name
#: it does not know. A result says the request was received, not that the
#: action succeeded.
SCHEDULED = "scheduled"
NOT_IN_THIS_VERSION = "not_in_this_version"
UNKNOWN_ACTION = "unknown_action"
#: Written by ``after_commit`` for the actions it runs (``drop_unused``):
#: done, or not run (the lease was short, the keepalive gave up, the
#: transaction conflicted). A failure records the exception's type name.
DONE = "done"
INTERRUPTED = "interrupted"


def _mapping(site: Any) -> Any:
    from zope.annotation.interfaces import IAnnotations

    found = IAnnotations(site).get(REQUESTS_KEY)
    if found is None:
        raise ManifestMissing("the requests mapping is made at install")
    return found


def request(site: Any, action: str, *, now: float) -> None:
    """Ask the worker to run ``action``; asking again keeps the first time."""
    stored = _mapping(site)
    pending = dict(stored.get(PENDING, {}))
    if action in pending:
        return
    pending[action] = float(now)
    stored[PENDING] = pending


def take(site: Any) -> list[str]:
    """The actions asked for, oldest first; they are removed."""
    stored = _mapping(site)
    pending: Mapping[str, float] = stored.get(PENDING, {})
    if not pending:
        return []
    taken = sorted(pending, key=lambda name: (pending[name], name))
    stored[PENDING] = {}
    return taken


def record_result(site: Any, action: str, *, ok: bool, detail: str, now: float) -> None:
    stored = _mapping(site)
    result = {"action": action, "ok": bool(ok), "detail": str(detail), "at": now}
    results = dict(stored.get(RESULTS, {}))
    results[action] = result
    stored[RESULTS] = results
    stored[LAST] = result


def pending(site: Any) -> dict[str, float]:
    """Actions asked for and not taken yet, with the time they were asked."""
    return dict(_mapping(site).get(PENDING, {}))


def results(site: Any) -> dict[str, dict[str, Any]]:
    return {key: dict(value) for key, value in _mapping(site).get(RESULTS, {}).items()}


def last_result(site: Any) -> dict[str, Any] | None:
    found = _mapping(site).get(LAST)
    return None if found is None else dict(found)


# -- in words, for the status page ------------------------------------------

_DETAIL_WORDS: Mapping[str, str] = {
    DONE: "done",
    INTERRUPTED: "stopped before the end; ask again",
    NOT_IN_THIS_VERSION: "not run by this version",
    UNKNOWN_ACTION: "not an action this version knows",
}


def describe(
    action: str,
    shown: object,
    *,
    outcome_in: str = "",
    words: Mapping[str, str] | None = None,
) -> str:
    """The line next to an action's button: a request still waiting (with
    the seconds since it was asked), else the last result, in words.

    ``shown`` is the status page's ``requests`` item (seconds already
    computed); anything else gives an empty line. ``outcome_in`` names the
    items where the outcome of a ``scheduled`` action shows. ``words`` are
    the action's own words for a detail, before the common ones.
    """
    from datetime import UTC
    from datetime import datetime

    if not isinstance(shown, Mapping):
        return ""
    waiting = shown.get("pending")
    if isinstance(waiting, Mapping) and action in waiting:
        seconds = int(float(waiting[action]))
        return f"Asked {seconds} seconds ago; not taken by the indexing worker yet."
    found = shown.get("results")
    result = found.get(action) if isinstance(found, Mapping) else None
    if not isinstance(result, Mapping):
        return ""
    at = datetime.fromtimestamp(float(result["at"]), UTC)
    when = at.strftime("%Y-%m-%d %H:%M:%S UTC")
    detail = str(result.get("detail", ""))
    if words and detail in words:
        return f"Last: {words[detail]} ({when})."
    if detail == SCHEDULED:
        line = f"Last: received and scheduled by the worker ({when})"
        if outcome_in:
            return f"{line}; whether it succeeded shows in {outcome_in}."
        return f"{line}."
    if detail in _DETAIL_WORDS:
        return f"Last: {_DETAIL_WORDS[detail]} ({when})."
    if result.get("ok"):
        return f"Last: {detail or 'done'} ({when})."
    return f"Last: failed, {detail} ({when})."
