"""The table of actions."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import requests

#: Every action of spec 08 section 8.3 that this version offers.
EXPECTED = {
    "optimize": (False, "worker"),
    "scan_duplicates": (False, "worker"),
    "reindex_all": (True, "request"),
    "build_restart": (True, "request"),
    "mark_ready": (True, "request"),
    "requeue_dead": (False, "request"),
    "drop_previous": (True, "request"),
}


def test_every_action_has_runner_and_confirm_flag() -> None:
    assert {
        name: (action.confirm, action.runs) for name, action in actions.ACTIONS.items()
    } == EXPECTED
    for name, action in actions.ACTIONS.items():
        assert action.name == name
        assert callable(action.runner)
        assert action.title
    assert {"optimize", "scan_duplicates"} == actions.WORKER_ACTIONS
    assert not set(actions.LATER) & set(actions.ACTIONS)


@pytest.mark.parametrize("name", ["", "rebuild_start", "OPTIMIZE", None, ["optimize"]])
def test_unknown_action_is_rejected(name: Any) -> None:
    with pytest.raises(actions.UnknownAction):
        actions.get(name)
    with pytest.raises(actions.UnknownAction):
        actions.run(object(), name, now=1.0)


@pytest.mark.parametrize("name", sorted(actions.WORKER_ACTIONS))
def test_worker_actions_are_only_recorded(site: Any, name: str) -> None:
    message = actions.run(site, name, now=5.0)
    assert "asked" in message
    assert requests.pending(site) == {name: 5.0}


@pytest.mark.parametrize("name", ["drop_unused"])
def test_worker_actions_are_not_offered_yet(site: Any, name: str) -> None:
    assert name in actions.LATER
    with pytest.raises(actions.UnknownAction):
        actions.run(site, name, now=5.0)
    assert requests.pending(site) == {}
    # Their runner only records the request, for when they are offered.
    assert "asked" in actions.ask_worker(name)(site, 5.0)
    assert requests.pending(site) == {name: 5.0}


def test_drop_previous_needs_a_previous_table(site: Any) -> None:
    from collective.lancedb.maintenance import manifest

    with pytest.raises(actions.ActionRefused):
        actions.run(site, "drop_previous", now=1.0)
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    actions.run(site, "drop_previous", now=2.0)
    found = manifest.read(site)
    assert found is not None and found.previous == 0
