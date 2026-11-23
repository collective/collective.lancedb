"""A range of the periodic reconciliation that meets an edit gives way, and
is counted apart from the other conflicts on the status page."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_worker import Session
from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401

from collective.lancedb.maintenance.status import plain


def reconcile_with(world: World, *, conflict: bool) -> Any:  # noqa: F811
    def reconcile(session: Any, backend: Any, **kwargs: Any) -> None:
        session.site["reconciled"] = session.site.get("reconciled", 0) + 1
        if conflict:
            # Another transaction changes the same object first: the
            # commit of the reconciliation's range fails.
            with world.edit() as sites:
                sites[session.site_id]["reconciled"] = -1

    return reconcile


def test_a_conflict_of_the_reconciliation_is_counted_on_its_own(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        Session, "reconcile", reconcile_with(world, conflict=True), raising=False
    )
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    status = worker.status()
    assert status.reconcile_conflicts >= 1
    assert status.conflicts == 0
    assert status.sweep_conflicts == 0
    assert status.after_commit_conflicts == 0
    assert plain(status)["reconcile_conflicts"] == status.reconcile_conflicts


def test_a_reconciliation_without_a_conflict_counts_none(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        Session, "reconcile", reconcile_with(world, conflict=False), raising=False
    )
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    assert world.read("/a")["reconciled"] >= 1
    status = worker.status()
    assert status.reconcile_conflicts == 0
    assert status.conflicts == 0
    assert plain(status)["reconcile_conflicts"] == 0
