from __future__ import annotations

import dataclasses

from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.vectorize import VectorizeReport

CHUNKS = chunks_table_name("/site")


def test_constants() -> None:
    assert vectorize.DOCS_PER_TICK == 8
    assert vectorize.CHUNKS_PER_TICK == 64
    assert vectorize.CURSOR_SCAN == 500
    assert vectorize.MAX_TICK_SECONDS == 5.0
    assert vectorize.MAX_ATTEMPTS == 5
    assert vectorize.STAGES == (
        "chunking_failed",
        "embedding_failed",
        "chunk_write_failed",
    )


def test_report_progressed_rules() -> None:
    idle = VectorizeReport(done=0, skipped=0, failed={}, unavailable=None)
    assert not idle.progressed
    assert idle.written == {}
    assert (idle.cursor_moved, idle.state_changed) == (False, False)
    assert idle.rebuild_step is None
    for change in (
        {"done": 1},
        {"skipped": 3},
        {"cursor_moved": True},
        {"state_changed": True},
    ):
        assert dataclasses.replace(idle, **change).progressed, change  # type: ignore[arg-type]
    # Only failures: not progress. They stop after a few attempts, so the
    # worker may wait before the next tick.
    assert not dataclasses.replace(idle, failed={"a": "embedding_failed"}).progressed
    assert not dataclasses.replace(idle, written={CHUNKS: 0}).progressed


def test_unavailable_report_is_never_progress() -> None:
    # A worker that cannot embed must not loop without waiting, whatever
    # else happened in the tick (the state may just have become "building").
    report = VectorizeReport(
        done=2,
        skipped=5,
        failed={},
        unavailable="embedding_unavailable",
        cursor_moved=True,
        state_changed=True,
        written={CHUNKS: 9},
    )
    assert not report.progressed
    assert dataclasses.replace(report, unavailable=None).progressed


def test_rebuild_step_does_not_decide_progress() -> None:
    idle = VectorizeReport(done=0, skipped=0, failed={}, unavailable=None)
    # A finished step changes the state, and that is the progress; a
    # waiting step comes with the reason it waits for.
    assert not dataclasses.replace(idle, rebuild_step=(True, "done")).progressed
    waiting = dataclasses.replace(
        idle, rebuild_step=(False, "vector_disabled"), unavailable="vector_disabled"
    )
    assert not waiting.progressed
