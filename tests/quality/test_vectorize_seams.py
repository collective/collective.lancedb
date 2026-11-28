"""The worker's side calls the real vector/vectorize.py, in the shape the
module defines.

The Plone session looks the module up in one place; a stand-in there (as
the tests of the seams use) must never be what the rest of the tests run.
"""

from __future__ import annotations

import importlib
import inspect
from typing import Any

from collective.lancedb.indexing import plone

VECTORIZE = "collective.lancedb.vector.vectorize"


def test_the_session_looks_up_the_real_module() -> None:
    assert plone._vectorize() is importlib.import_module(VECTORIZE)


def bind(name: str, *args: Any, **kwargs: Any) -> None:
    function = getattr(importlib.import_module(VECTORIZE), name)
    inspect.signature(function).bind(*args, **kwargs)


def test_after_apply_takes_what_the_session_passes() -> None:
    bind("after_apply", "site", "backend", "batch", "result")


def test_mark_missed_takes_what_the_session_passes() -> None:
    bind("mark_missed", "site", ValueError("a bug"), "batch", "result")


def test_tick_takes_what_the_session_passes() -> None:
    bind(
        "tick",
        "site",
        "backend",
        now=0.0,
        clock=lambda: 0.0,
        lease_ok=lambda: True,
        keepalive=lambda: None,
    )


def test_request_rebuild_takes_what_the_session_passes() -> None:
    bind("request_rebuild", "site")


def test_the_index_mark_takes_what_the_session_passes() -> None:
    bind("mark_index_building", "site", now=0.0)
    bind("clear_index_building", "site")


def test_build_vector_index_takes_what_the_session_passes() -> None:
    bind(
        "build_vector_index",
        "site",
        "backend",
        lease_ok=lambda: True,
        keepalive=lambda: None,
    )


def test_preload_takes_what_the_runner_passes() -> None:
    bind("preload_if_enabled", "db")
    bind("preload_if_enabled", "db", reader=True)


def test_the_report_has_what_the_session_reads() -> None:
    report = importlib.import_module(VECTORIZE).VectorizeReport(
        done=0, skipped=0, failed={}, unavailable=None
    )
    assert report.progressed is False
    assert dict(report.written) == {}
