"""The table of actions."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import requests

#: Every maintenance action that this version offers.
EXPECTED = {
    "optimize": (False, "worker"),
    "scan_duplicates": (False, "worker"),
    "drop_unused": (True, "worker"),
    "reindex_all": (True, "request"),
    "build_restart": (True, "request"),
    "mark_ready": (True, "request"),
    "requeue_dead": (False, "request"),
    "drop_previous": (True, "request"),
    "rebuild_start": (True, "request"),
    "rebuild_discard": (False, "request"),
    "rollback": (True, "request"),
    "vector_retry_failed": (False, "request"),
    "vector_rebuild": (True, "worker"),
    "vector_index": (True, "worker"),
    "store_rebind_new": (True, "request"),
    "store_adopt": (True, "request"),
}


def test_every_action_has_runner_and_confirm_flag() -> None:
    assert {
        name: (action.confirm, action.runs) for name, action in actions.ACTIONS.items()
    } == EXPECTED
    for name, action in actions.ACTIONS.items():
        assert action.name == name
        assert callable(action.runner)
        assert action.title
    assert {
        "optimize",
        "scan_duplicates",
        "drop_unused",
        "vector_rebuild",
        "vector_index",
    } == actions.WORKER_ACTIONS
    assert not set(actions.LATER) & set(actions.ACTIONS)


def test_no_action_is_left_in_later() -> None:
    assert actions.LATER == ()


@pytest.mark.parametrize("name", ["", "rebuild", "OPTIMIZE", None, ["optimize"]])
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


def test_drop_previous_needs_a_previous_table(site: Any) -> None:
    from collective.lancedb.maintenance import manifest

    with pytest.raises(actions.ActionRefused):
        actions.run(site, "drop_previous", now=1.0)
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    actions.run(site, "drop_previous", now=2.0)
    found = manifest.read(site)
    assert found is not None and found.previous == 0


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    from collective.lancedb.catalog import build_store
    from collective.lancedb.catalog.build_state import READY
    from collective.lancedb.catalog.build_state import Marker
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings

    monkeypatch.setattr(build_store, "load", lambda site: Marker(READY))
    with use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)):
        yield


def test_rebuild_start_and_discard(site: Any, ready: Any) -> None:
    from collective.lancedb.maintenance import manifest

    assert "table 2" in actions.run(site, "rebuild_start", now=1.0)
    assert manifest.writes_held(site) == "rebuild"
    with pytest.raises(actions.ActionRefused, match="started already"):
        actions.run(site, "rebuild_start", now=2.0)
    assert "discarded" in actions.run(site, "rebuild_discard", now=3.0)
    assert manifest.writes_held(site) is None
    with pytest.raises(actions.ActionRefused, match="no rebuild was started"):
        actions.run(site, "rebuild_discard", now=4.0)


def test_rebuild_start_refused_says_why(
    site: Any, ready: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.catalog import build_store
    from collective.lancedb.catalog.build_state import Marker

    monkeypatch.setattr(build_store, "load", lambda site: Marker("building"))
    with pytest.raises(actions.ActionRefused, match="not built yet"):
        actions.run(site, "rebuild_start", now=1.0)


def test_rollback_uses_the_process_backend(
    site: Any, ready: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend import shared
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.indexing.outbox import ensure_outbox
    from collective.lancedb.indexing.state import get_writer_state
    from collective.lancedb.maintenance import manifest

    ensure_outbox(site)  # made at install
    backend = FakeBackend()
    monkeypatch.setattr(shared, "get_backend", lambda root: backend)
    monkeypatch.setattr(
        type(site), "_p_jar", type("Jar", (), {"root": lambda s: {}})(), raising=False
    )
    with pytest.raises(actions.ActionRefused, match="no previous table"):
        actions.run(site, "rollback", now=1.0)
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    with pytest.raises(actions.ActionRefused, match="no longer exists"):
        actions.run(site, "rollback", now=2.0)
    backend.ensure_table(manifest.previous_table(site))
    message = actions.run(site, "rollback", now=3.0)
    assert "table 1 answers again" in message
    assert "index every document again" in message
    assert manifest.read(site).active == 1
    state = get_writer_state(site)
    assert state is not None
    assert state.published() is not None


@pytest.mark.parametrize("name", ["rebuild_start", "rebuild_discard", "build_restart"])
def test_site_without_records_is_refused_with_the_fix(
    bare_site: Any, name: str
) -> None:
    with pytest.raises(actions.ActionRefused, match="apply the profile"):
        actions.run(bare_site, name, now=1.0)


@pytest.mark.parametrize("name", ["rollback", "drop_previous", "build_restart"])
def test_unreadable_record_is_refused(site: Any, name: str) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.maintenance import manifest

    IAnnotations(site)[manifest.MANIFEST_KEY]["active"] = "not a number"
    with pytest.raises(actions.ActionRefused, match="manifest_broken"):
        actions.run(site, name, now=1.0)


def test_confirmed_actions_explain_what_they_cost() -> None:
    start = actions.ACTIONS["rebuild_start"].note
    assert "not written to the index until the switch" in start
    rollback = actions.ACTIONS["rollback"].note
    assert "Index every document again" in rollback
    for name, action in actions.ACTIONS.items():
        if action.note:
            assert action.confirm, name


def test_scheduled_actions_name_where_their_outcome_shows() -> None:
    # The worker records "scheduled" for these: the page says where to look.
    for name in ("optimize", "scan_duplicates"):
        assert actions.ACTIONS[name].outcome_in, name
    for name, action in actions.ACTIONS.items():
        if action.outcome_in:
            assert action.runs == "worker", name


def test_vector_retry_failed_runs_in_the_request(site: Any) -> None:
    from collective.lancedb.vector.state import ensure_record

    assert actions.run(site, "vector_retry_failed", now=1.0) == (
        "0 documents set aside will be embedded again"
    )
    record = ensure_record(site)
    record.failed["u1"] = "embedding_failed"
    record.failed["u2"] = "chunking_failed"
    message = actions.run(site, "vector_retry_failed", now=2.0)
    assert message == "2 documents set aside will be embedded again"
    assert len(record.failed) == 0
    assert set(record.pending) == {"u1", "u2"}
    # Run in the request: nothing is asked of the worker.
    assert requests.pending(site) == {}


def test_vector_rebuild_is_asked_of_the_worker_and_says_what_it_costs(
    site: Any,
) -> None:
    action = actions.ACTIONS["vector_rebuild"]
    assert "chunks_not_built" in action.note
    assert "vector.state" in action.outcome_in
    assert "asked" in actions.run(site, "vector_rebuild", now=3.0)
    assert requests.pending(site) == {"vector_rebuild": 3.0}


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        ("not_writer", "role writer"),
        ("no_worker", "no indexing worker"),
        ("store_ok", "already matches"),
        ("lease_held", "wait until its lease expires"),
        ("worker_blocked", "remove what stops the worker"),
        ("not_bound", "could not be adopted"),
        ("conflict", "press again"),
    ],
)
def test_store_recovery_refusals_say_what_to_do(
    site: Any, monkeypatch: pytest.MonkeyPatch, reason: str, words: str
) -> None:
    from collective.lancedb.indexing import plone as plone_session
    from collective.lancedb.store import StoreBindRefused

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise StoreBindRefused(reason)

    monkeypatch.setattr(plone_session, "recover_store", refuse)
    monkeypatch.setattr(
        type(site), "_p_jar", type("Jar", (), {"db": lambda s: None})(), raising=False
    )
    for name in ("store_rebind_new", "store_adopt"):
        with pytest.raises(actions.ActionRefused, match=words):
            actions.run(site, name, now=1.0)


def test_store_recovery_actions_are_confirmed_and_explained() -> None:
    new = actions.ACTIONS["store_rebind_new"]
    adopt = actions.ACTIONS["store_adopt"]
    assert (new.confirm, new.runs) == (True, "request")
    assert (adopt.confirm, adopt.runs) == (True, "request")
    assert "every site's index is built again" in new.note
    assert "the tables in the directory are used as they are" in adopt.note
