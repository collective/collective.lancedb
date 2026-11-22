"""The embedding model is loaded in the background once the worker started."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from tests.unit.test_runner import Event
from tests.unit.test_runner import StubWorker
from tests.unit.test_runner import clean  # noqa: F401
from tests.unit.test_runner import settings
from tests.vectorize_stand_in import StandIn

from collective.lancedb.config import Role
from collective.lancedb.config import use_settings
from collective.lancedb.indexing import plone as plone_session
from collective.lancedb.indexing import runner


@pytest.fixture
def vectorize(monkeypatch: pytest.MonkeyPatch) -> StandIn:
    stand_in = StandIn()
    monkeypatch.setattr(plone_session, "_vectorize", lambda: stand_in)
    monkeypatch.setattr(runner, "_preload_thread", None)
    return stand_in


def start(role: Role = Role.WRITER, requests: int = 1) -> None:
    with use_settings(settings(role)):
        runner.on_database_opened(Event())
        for _ in range(requests):
            runner.on_pub_start(object())


def wait_for_preload() -> None:
    thread = runner._preload_thread
    if thread is not None:
        thread.join(5)
        assert not thread.is_alive()


def test_preload_runs_once_after_the_worker_starts(vectorize: StandIn) -> None:
    start(requests=2)
    wait_for_preload()
    with use_settings(settings(Role.WRITER)):
        runner.start_worker(Event.database)  # the running worker is kept
    wait_for_preload()
    assert StubWorker.started == 1
    assert vectorize.preloads == [Event.database]


def test_preload_does_not_hold_up_the_start(
    vectorize: StandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    entered = threading.Event()

    def slow(db: Any, **kw: Any) -> None:
        entered.set()
        release.wait(5)

    monkeypatch.setattr(vectorize, "preload_if_enabled", slow)
    start()
    assert entered.wait(5)
    # The start returned and the worker runs while the model still loads.
    assert StubWorker.started == 1
    thread = runner._preload_thread
    assert thread is not None and thread.daemon and thread.is_alive()
    release.set()
    wait_for_preload()


def test_a_writer_preloads_as_a_writer(vectorize: StandIn) -> None:
    start()
    wait_for_preload()
    assert vectorize.preload_readers == [False]


def test_a_reader_preloads_once_as_a_reader(vectorize: StandIn) -> None:
    # A reader's first hybrid search must not load the model itself; the
    # reader loads it without downloading (a request never downloads).
    start(Role.READER, requests=3)
    wait_for_preload()
    assert StubWorker.started == 0
    assert vectorize.preloads == [Event.database]
    assert vectorize.preload_readers == [True]


def test_no_preload_for_a_process_that_neither_searches_nor_writes(
    vectorize: StandIn,
) -> None:
    start(Role.NONE)
    wait_for_preload()
    assert vectorize.preloads == []


def test_no_preload_in_a_process_forked_after_database_opened(
    vectorize: StandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "forked_after_open", lambda: True)
    start()
    wait_for_preload()
    assert vectorize.preloads == []


def test_preload_failure_is_logged_and_the_worker_stays(
    vectorize: StandIn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(db: Any, **kw: Any) -> None:
        raise RuntimeError("cannot load")

    monkeypatch.setattr(vectorize, "preload_if_enabled", broken)
    start()
    wait_for_preload()
    assert runner.current_worker() is not None
    assert any("embedding model" in record.message for record in caplog.records)
