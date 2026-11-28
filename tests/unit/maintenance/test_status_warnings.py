"""The warnings of the status page."""

from __future__ import annotations

import ast
import inspect
from typing import Any

import pytest

from collective.lancedb.backend import shared
from collective.lancedb.maintenance import status


def emitted() -> set[str]:
    tree = ast.parse(inspect.getsource(status))
    found = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "warn"
        ):
            argument = node.args[0]
            assert isinstance(argument, ast.Constant), ast.dump(node)
            found.add(argument.value)
    return found


def test_every_emitted_warning_is_in_WARNINGS() -> None:
    assert emitted() <= status.WARNINGS
    # Codes not emitted yet belong to parts that come later.
    assert status.WARNINGS - emitted() == set()


def test_unknown_warning_is_refused() -> None:
    collector = status._Collector(object(), 0.0)
    with pytest.raises(AssertionError):
        collector.warn("not_a_code")


@pytest.mark.parametrize("state,warned", [("catching_up", False), ("stale", True)])
def test_catching_up_is_not_a_warning(
    site: Any, monkeypatch: pytest.MonkeyPatch, state: str, warned: bool
) -> None:
    from dataclasses import dataclass

    @dataclass
    class Freshness:
        state: str

    class Tracker:
        def report(self, table: Any) -> Any:
            return Freshness(state)

    monkeypatch.setattr(shared, "freshness_tracker", lambda: Tracker())
    collector = status._Collector(site, 0.0)
    status._lance_items(collector)
    assert ("reader_stale" in collector.warnings) is warned
    assert collector.values["freshness"] == {"state": state}
    # No ZODB connection here: the backend items are unreadable, not fatal.
    assert "rows" in collector.unreadable


def test_plain_keeps_builtin_types_only() -> None:
    from pathlib import Path

    from collective.lancedb.config import Role

    value = status.plain({"a": (Path("/x"), Role.WRITER, {1: frozenset({2})})})
    assert value == {"a": ["/x", "writer", {"1": [2]}]}


def test_rebuild_cursor_is_not_shown(site: Any) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.maintenance import manifest

    IAnnotations(site)[manifest.REBUILD_KEY].update(
        {"seq": 2, "started_at": 1.0, "cursor": "a-secret-uid", "copied": 3}
    )
    collector = status._Collector(site, 5.0)
    status._manifest_items(collector)
    assert collector.values["rebuild"] == {
        "seq": 2,
        "started_at": 1.0,
        "copied": 3,
        "failed_reason": None,
    }
    assert "a-secret-uid" not in repr(collector.values)


# -- the note shown while writing is paused ----------------------------------


@pytest.mark.parametrize("reason", ["rebuild", "columns", "schema"])
def test_held_note_says_optimize_waits(reason: str) -> None:
    from collective.lancedb.maintenance.status import held_note

    note = held_note({"reason": reason, "seconds": None})
    assert f"Writing to the table is paused ({reason})" in note
    assert "Optimize the table is only scheduled" in note


@pytest.mark.parametrize("value", [None, {}, "rebuild", {"seconds": 3.0}])
def test_no_held_note_when_writing(value: object) -> None:
    from collective.lancedb.maintenance.status import held_note

    assert held_note(value) == ""


def test_distrusted_rows_ask_for_a_whole_build(site: Any) -> None:
    """08-F2: after a rollback the page asks the administrator to index
    every document again, until a whole build has ended."""
    from collective.lancedb.indexing.outbox import ensure_outbox

    outbox = ensure_outbox(site)
    collector = status._Collector(site, 0.0)
    status._zodb_items(collector)
    assert "rows_distrusted" not in collector.warnings
    assert collector.values["outbox"]["rows_distrusted"] is False
    outbox.distrust_rows(now=1)
    collector = status._Collector(site, 0.0)
    status._zodb_items(collector)
    assert "rows_distrusted" in collector.warnings
    assert collector.values["outbox"]["rows_distrusted"] is True
