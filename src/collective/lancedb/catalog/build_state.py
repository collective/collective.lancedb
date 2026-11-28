"""The build marker of a site: may the full-text index answer yet?

Pure values and transitions; no Plone, no storage. The marker says only
whether searches may be answered: the progress of a build lives in the
outbox. A transition that does not apply returns the marker unchanged, so a
build that is still running cannot undo a marker an administrator set.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

NOT_BUILT = "not_built"
BUILDING = "building"
READY = "ready"
FAILED = "failed"
STATES = frozenset({NOT_BUILT, BUILDING, READY, FAILED})


@dataclass(frozen=True)
class Marker:
    state: str
    table_created: bool = False
    #: Epoch seconds when the build started, and when it ended.
    started: int | None = None
    finished: int | None = None
    #: Why the build failed: a fixed name, never an exception message.
    reason: str = ""


class Broken:
    """A marker that cannot be read."""

    def __repr__(self) -> str:
        return "BROKEN"


BROKEN = Broken()


class Refused(ValueError):
    """The transition is not allowed."""


def from_values(values: object) -> Marker | Broken:
    """The marker stored as ``values``; anything unexpected is ``BROKEN``."""
    if not isinstance(values, dict):
        return BROKEN
    names = {f.name for f in dataclasses.fields(Marker)}
    if set(values) - names or "state" not in values:
        return BROKEN
    state = values["state"]
    table_created = values.get("table_created", False)
    started = values.get("started")
    finished = values.get("finished")
    reason = values.get("reason", "")
    if (
        not isinstance(state, str)
        or state not in STATES
        or not isinstance(table_created, bool)
        or not _is_time(started)
        or not _is_time(finished)
        or not isinstance(reason, str)
    ):
        return BROKEN
    return Marker(state, table_created, started, finished, reason)


def _is_time(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def to_values(marker: Marker) -> dict[str, object]:
    return dataclasses.asdict(marker)


def initial() -> Marker:
    return Marker(NOT_BUILT)


def building(current: Marker, *, now: int) -> Marker:
    if current.state != NOT_BUILT:
        return current
    return Marker(BUILDING, table_created=current.table_created, started=now)


def ready(current: Marker, *, now: int) -> Marker:
    if current.state != BUILDING:
        return current
    return dataclasses.replace(current, state=READY, finished=now)


def failed(current: Marker, *, reason: str, now: int) -> Marker:
    if current.state != BUILDING:
        return current
    return dataclasses.replace(current, state=FAILED, finished=now, reason=reason)


def created_table(current: Marker) -> Marker:
    return dataclasses.replace(current, table_created=True)


def manual_ready(
    current: Marker | Broken, *, has_table: bool, catalog_empty: bool, now: int
) -> Marker:
    """An administrator declares the index ready.

    Refused from a broken marker, and without a table unless the site has no
    content: answering from a missing table would show an empty site.
    """
    if not isinstance(current, Marker):
        raise Refused("the marker cannot be read")
    if not has_table and not catalog_empty:
        raise Refused("there is no table and the catalog is not empty")
    if current.state == READY:
        return current
    return dataclasses.replace(current, state=READY, finished=now, reason="")


def reset(current: Marker | Broken | None) -> Marker:
    """Back to not built; whether the table was ever created is kept."""
    if not isinstance(current, Marker):
        return initial()
    return Marker(NOT_BUILT, table_created=current.table_created)
