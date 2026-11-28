"""Declaring reasons without a request: counts, logs and collected()."""

from __future__ import annotations

import logging
import threading

import pytest

from collective.lancedb import declare as declare_module
from collective.lancedb.declare import collected
from collective.lancedb.declare import counts
from collective.lancedb.declare import declare


@pytest.fixture(autouse=True)
def no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    import zope.globalrequest

    monkeypatch.setattr(zope.globalrequest, "getRequest", lambda: None)


def test_collected_is_nested_and_identity_removed() -> None:
    with collected() as outer:
        declare("not_built")
        with collected() as inner:
            declare("lance_error")
        # An equal list elsewhere in the stack is not the one removed.
        with collected() as twin:
            twin.extend(outer)
            declare("incomplete")
        declare("parse_error")
    assert outer == ["not_built", "lance_error", "incomplete", "parse_error"]
    assert inner == ["lance_error"]
    assert twin == ["not_built", "lance_error", "incomplete"]
    assert declare_module._stack() == []


def test_collected_does_not_leak_after_exception() -> None:
    with pytest.raises(RuntimeError), collected() as seen:
        declare("not_built")
        raise RuntimeError
    assert seen == ["not_built"]
    assert declare_module._stack() == []
    with collected() as later:
        pass
    assert later == []


def test_collected_is_per_thread() -> None:
    other: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def run() -> None:
        with collected() as seen:
            started.set()
            release.wait(5)
            other.extend(seen)

    thread = threading.Thread(target=run)
    with collected() as mine:
        thread.start()
        started.wait(5)
        declare("not_built")
        release.set()
        thread.join(5)
    assert mine == ["not_built"]
    assert other == []


def test_declare_without_request_only_counts_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    before = counts().get("build_failed", 0)
    with caplog.at_level(logging.INFO, logger="collective.lancedb.declare"):
        declare("build_failed")
    assert counts()["build_failed"] == before + 1
    assert "build_failed" in caplog.text


def test_log_and_counts_have_no_query_or_uid(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="collective.lancedb.declare"):
        declare("parse_error")
    (record,) = [r for r in caplog.records if r.name == "collective.lancedb.declare"]
    assert record.getMessage() == "full-text search: parse_error"
    assert all(isinstance(value, int) for value in counts().values())
