"""The build marker: its values and its transitions."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from collective.lancedb.catalog.build_state import BROKEN
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import FAILED
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.build_state import Refused
from collective.lancedb.catalog.build_state import building
from collective.lancedb.catalog.build_state import created_table
from collective.lancedb.catalog.build_state import failed
from collective.lancedb.catalog.build_state import from_values
from collective.lancedb.catalog.build_state import initial
from collective.lancedb.catalog.build_state import manual_ready
from collective.lancedb.catalog.build_state import ready
from collective.lancedb.catalog.build_state import reset
from collective.lancedb.catalog.build_state import to_values

ALL = [
    Marker(NOT_BUILT),
    Marker(BUILDING, started=1),
    Marker(READY, started=1, finished=2),
    Marker(FAILED, started=1, finished=2, reason="cursor_lost"),
]


def test_initial_is_not_built() -> None:
    assert initial() == Marker(NOT_BUILT, table_created=False)


@pytest.mark.parametrize("current", ALL, ids=lambda m: m.state)
def test_building_only_from_not_built(current: Marker) -> None:
    result = building(dataclasses.replace(current, table_created=True), now=10)
    if current.state == NOT_BUILT:
        assert result == Marker(BUILDING, table_created=True, started=10)
    else:
        assert result == dataclasses.replace(current, table_created=True)


@pytest.mark.parametrize("current", ALL, ids=lambda m: m.state)
def test_ready_only_from_building(current: Marker) -> None:
    result = ready(current, now=20)
    if current.state == BUILDING:
        assert result == Marker(READY, started=1, finished=20)
    else:
        assert result == current


@pytest.mark.parametrize("current", ALL, ids=lambda m: m.state)
def test_failed_only_from_building(current: Marker) -> None:
    result = failed(current, reason="cursor_lost", now=20)
    if current.state == BUILDING:
        assert result == Marker(FAILED, started=1, finished=20, reason="cursor_lost")
    else:
        assert result == current


@pytest.mark.parametrize("current", [*ALL, BROKEN, None], ids=repr)
def test_reset_keeps_table_created(current: Any) -> None:
    if isinstance(current, Marker):
        current = dataclasses.replace(current, table_created=True)
        assert reset(current) == Marker(NOT_BUILT, table_created=True)
    else:
        assert reset(current) == initial()


def test_created_table() -> None:
    assert created_table(Marker(BUILDING, started=1)) == Marker(
        BUILDING, table_created=True, started=1
    )


@pytest.mark.parametrize("current", ALL, ids=lambda m: m.state)
def test_manual_ready_refused_without_table(current: Marker) -> None:
    with pytest.raises(Refused):
        manual_ready(current, has_table=False, catalog_empty=False, now=5)
    # A site without content may be ready without a table.
    assert manual_ready(current, has_table=False, catalog_empty=True, now=5).state == (
        READY
    )
    result = manual_ready(current, has_table=True, catalog_empty=False, now=5)
    assert result.state == READY
    assert result.finished == (current.finished if current.state == READY else 5)


def test_manual_ready_refused_from_broken() -> None:
    with pytest.raises(Refused):
        manual_ready(BROKEN, has_table=True, catalog_empty=False, now=5)


@pytest.mark.parametrize(
    "values",
    [
        {"state": "ready", "extra": 1},
        {"state": "done"},
        {"state": 1},
        {"table_created": True},
        {"state": "ready", "table_created": "yes"},
        {"state": "ready", "started": "1"},
        {"state": "ready", "started": True},
        {"state": "ready", "reason": None},
        ["ready"],
        "ready",
        None,
    ],
    ids=repr,
)
def test_unknown_field_is_broken(values: Any) -> None:
    assert from_values(values) is BROKEN


@pytest.mark.parametrize(
    "marker",
    [*ALL, Marker(READY, table_created=True, started=None, finished=3)],
    ids=lambda m: m.state,
)
def test_round_trip_values(marker: Marker) -> None:
    values = to_values(marker)
    assert from_values(values) == marker
    assert from_values({"state": marker.state}) == Marker(marker.state)


def test_marker_has_no_progress_fields() -> None:
    names = {f.name for f in dataclasses.fields(Marker)}
    assert names == {"state", "table_created", "started", "finished", "reason"}
