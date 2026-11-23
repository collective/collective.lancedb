"""A writer that takes the lease lets each site's session clear the marks
of work a stopped process left under way."""

from __future__ import annotations

from typing import Any

import pytest
from tests.unit.test_worker import Session
from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401


def test_the_session_hears_once_that_the_lease_was_taken(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heard: list[str] = []

    def after_lease_taken(session: Any) -> None:
        heard.append(session.site_id)

    monkeypatch.setattr(Session, "after_lease_taken", after_lease_taken, raising=False)
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    assert sorted(heard) == ["/a", "/b"]
    world.save("/a", "u2")
    worker.tick()
    # Once per taking of the lease, not per tick.
    assert sorted(heard) == ["/a", "/b"]


def test_a_session_without_the_hook_is_recovered_as_before(
    world: World,  # noqa: F811
) -> None:
    assert not hasattr(Session, "after_lease_taken")
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    assert worker.status().holds_lease
