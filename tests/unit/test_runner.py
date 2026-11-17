from __future__ import annotations

import signal
from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.config import ConfigurationError
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing import runner
from collective.lancedb.indexing import signals


class StubWorker:
    started = 0
    stopped = 0

    def __init__(self, db: Any, sites: Any, settings: Any) -> None:
        self.db = db

    def start(self) -> None:
        StubWorker.started += 1

    def stop(self) -> None:
        StubWorker.stopped += 1


class Event:
    database = object()


@pytest.fixture(autouse=True)
def clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "IndexWorker", StubWorker)
    monkeypatch.setattr(runner, "_db", None)
    monkeypatch.setattr(runner, "_worker", None)
    monkeypatch.setattr(runner, "_warned_fork", False)
    StubWorker.started = StubWorker.stopped = 0


def settings(role: Role) -> Settings:
    return Settings(role=role, uri=None, client_home=Path("/tmp"))


def test_database_opened_keeps_the_db_and_starts_nothing() -> None:
    with use_settings(settings(Role.WRITER)):
        runner.on_database_opened(Event())
    assert runner._db is Event.database
    assert StubWorker.started == 0


def test_misspelt_role_stops_at_database_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb import config

    monkeypatch.setattr(config, "_current", None)
    monkeypatch.setenv("COLLECTIVE_LANCEDB_ROLE", "wrtier")
    monkeypatch.setattr(config, "_client_home", lambda: Path("/tmp"))
    with pytest.raises(ConfigurationError):
        runner.on_database_opened(Event())


@pytest.mark.parametrize(("role", "started"), [(Role.WRITER, 1), (Role.READER, 0)])
def test_worker_starts_on_first_request_only_for_writer(
    role: Role, started: int
) -> None:
    with use_settings(settings(role)):
        runner.on_database_opened(Event())
        runner.on_pub_start(object())
        runner.on_pub_start(object())
    assert StubWorker.started == started


def test_no_worker_without_a_request() -> None:
    with use_settings(settings(Role.WRITER)):
        runner.on_database_opened(Event())
    assert runner.current_worker() is None


def test_no_worker_in_a_process_forked_after_database_opened(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(runner, "forked_after_open", lambda: True)
    with use_settings(settings(Role.WRITER)):
        runner.on_database_opened(Event())
        runner.on_pub_start(object())
        runner.on_pub_start(object())
    assert StubWorker.started == 0
    assert runner.current_worker() is None
    assert sum("forked" in record.message for record in caplog.records) == 1


def test_stop_worker_stops_it() -> None:
    with use_settings(settings(Role.WRITER)):
        runner.on_database_opened(Event())
        runner.on_pub_start(object())
    runner.stop_worker()
    assert StubWorker.stopped == 1
    assert runner.current_worker() is None


def test_sigterm_handler_requests_stop_then_exits() -> None:
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    calls: list[str] = []
    try:
        assert signals.install_sigterm(
            lambda: calls.append("stop"),
            wait=lambda timeout: calls.append(f"wait {timeout}"),
        )
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        with pytest.raises(SystemExit):
            handler(signal.SIGTERM, None)
        assert calls == ["stop", "wait 30.0"]
        # Another handler is in place now: not replaced.
        assert not signals.install_sigterm(lambda: None)
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_sigterm_handler_needs_the_main_thread() -> None:
    import threading

    result: list[bool] = []
    thread = threading.Thread(
        target=lambda: result.append(signals.install_sigterm(lambda: None))
    )
    thread.start()
    thread.join()
    assert result == [False]


def test_sigterm_handler_without_wait_only_requests_stop() -> None:
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    calls: list[str] = []
    try:
        assert signals.install_sigterm(lambda: calls.append("stop"))
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)  # returns: the loop ends by itself
        assert calls == ["stop"]
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.mark.parametrize(
    ("role", "installed"),
    [(Role.WRITER, True), (Role.READER, False), (Role.NONE, False)],
)
def test_sigterm_handler_only_for_writer(
    monkeypatch: pytest.MonkeyPatch, role: Role, installed: bool
) -> None:
    import atexit

    handlers: list[Any] = []
    exits: list[Any] = []
    monkeypatch.setattr(
        signals, "install_sigterm", lambda *a, **k: handlers.append(a) or True
    )
    monkeypatch.setattr(atexit, "register", exits.append)
    with use_settings(settings(role)):
        runner.on_process_starting(object())
    # Readers keep the server's own SIGTERM handling: they hold no lease.
    assert bool(handlers) is installed
    assert bool(exits) is installed
