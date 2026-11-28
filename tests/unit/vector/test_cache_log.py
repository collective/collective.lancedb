"""The counts of the vector cache are this process's only: a log line keeps
them when the cache becomes active or refused, and when the writer's
process stops."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from collective.lancedb.indexing import runner
from collective.lancedb.vector import cache as cache_module
from collective.lancedb.vector.cache import cache_use
from collective.lancedb.vector.cache import forget_cache_uses
from collective.lancedb.vector.cache import log_cache_counts

from .conftest import World
from .test_cache_lookup import activate
from .test_cache_lookup import make_cache
from .test_cache_lookup import spec_of


@pytest.fixture(autouse=True)
def no_uses() -> Iterator[None]:
    forget_cache_uses()
    yield
    forget_cache_uses()


def lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == cache_module.__name__ and record.levelno == logging.INFO
    ]


def test_a_cache_that_becomes_active_logs_its_counts(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    cache = make_cache(world, [])
    with caplog.at_level(logging.INFO, logger=cache_module.__name__):
        activate(world, cache)
    found = [line for line in lines(caplog) if ", active: " in line]
    assert len(found) == 1
    assert "state=active" in found[0]
    assert f"checked={cache.checked}" in found[0]


def test_a_refused_cache_logs_its_counts(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    cache = make_cache(world, [])
    with caplog.at_level(logging.INFO, logger=cache_module.__name__):
        # No revision: the cache is refused.
        cache.resolve(world.backend, None)
    assert cache.state == "refused"
    assert any(", refused: state=refused" in line for line in lines(caplog))


def test_a_cache_still_checking_logs_nothing_of_its_own(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    cache = make_cache(world, [])
    with caplog.at_level(logging.INFO, logger=cache_module.__name__):
        cache.resolve(world.backend, world.model.model_revision)
    assert cache.state == "checking"
    assert lines(caplog) == []


def test_stopping_logs_the_caches_this_process_looked_for(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    make_cache(world, [])
    looked = cache_use(world.backend, spec_of(world))
    looked.resolve(world.backend, world.model.model_revision)
    looked.missed = 7
    # A model whose table is not there, and one never looked for: no line.
    absent = cache_use(world.backend, replace(spec_of(world), model_id="absent/model"))
    absent.resolve(world.backend, world.model.model_revision)
    assert absent.state == "absent"
    cache_use(world.backend, replace(spec_of(world), model_id="other/model"))
    with caplog.at_level(logging.INFO, logger=cache_module.__name__):
        log_cache_counts()
    found = lines(caplog)
    assert len(found) == 1
    assert "process stopping: state=checking" in found[0]
    assert "missed=7" in found[0]
    assert "fake/" in found[0]


def test_stopping_the_worker_logs_the_cache_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class Worker:
        def stop(self) -> None:
            calls.append("stop")

    monkeypatch.setattr(runner, "_worker", Worker())
    monkeypatch.setattr(runner, "forked_after_open", lambda: False)
    monkeypatch.setattr(cache_module, "log_cache_counts", lambda: calls.append("log"))
    runner.stop_worker()
    assert calls == ["stop", "log"]


def test_a_process_without_a_worker_logs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(runner, "_worker", None)
    monkeypatch.setattr(cache_module, "log_cache_counts", lambda: calls.append("log"))
    runner.stop_worker()
    assert calls == []


def test_stopping_does_not_wait_for_a_cache_in_use(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    import threading
    import time

    make_cache(world, [])
    looked = cache_use(world.backend, spec_of(world))
    looked.resolve(world.backend, world.model.model_revision)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        # A worker thread that did not stop in time, inside the cache.
        with looked._lock:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with caplog.at_level(logging.INFO, logger=cache_module.__name__):
            log_cache_counts()
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        thread.join(5)
    found = lines(caplog)
    assert len(found) == 1
    assert "counts not read (in use)" in found[0]


def test_stopping_does_not_wait_for_the_list_of_caches(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import threading

    acquired = cache_module._uses_lock.acquire()
    assert acquired
    try:
        done = threading.Event()

        def stop() -> None:
            log_cache_counts()
            done.set()

        with caplog.at_level(logging.INFO, logger=cache_module.__name__):
            thread = threading.Thread(target=stop)
            thread.start()
            assert done.wait(1.0)
            thread.join(1)
    finally:
        cache_module._uses_lock.release()
    assert lines(caplog) == [
        "vector cache counts not read as the process stops: in use"
    ]
