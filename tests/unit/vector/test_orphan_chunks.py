"""Chunks of a document that is gone are removed, also after a failure.

A removal of chunks that fails once is caught inside the hook; the uid
has left the vector state by then, and a scan that read only the live
documents would never look at its chunks again. The same holds for a
document that is missing from a table that was taken back.
"""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.vectorize import VectorizeReport

from .conftest import World
from .conftest import gen


def test_chunks_of_a_deleted_document_go_after_a_failed_delete(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    delete = world.backend.delete_chunks

    def broken(*args: object, **kw: object) -> int:
        raise RuntimeError("the chunks table is unwell")

    world.backend.delete_chunks = broken  # type: ignore[method-assign]
    world.write(world.gone("a", 2))
    assert world.state.missed
    world.backend.delete_chunks = delete  # type: ignore[method-assign]
    world.run()
    assert world.chunk_counts() == {"b": 1}


def test_chunks_of_a_document_a_rollback_removed_go(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    # A rollback put back a table that never had "a"; it raised the epoch.
    world.backend.delete_rows(world.documents, ["a"])
    world.epoch = 2
    world.run()
    assert world.state.epoch_seen == 2
    assert world.chunk_counts() == {"b": 1}


def orphan(world: World, *uids: str) -> None:
    """Give ``uids`` chunks, then take their documents rows away behind the
    back of the vector side."""
    world.write(*(world.doc(uid) for uid in uids))
    world.run()
    world.backend.delete_rows(world.documents, list(uids))
    world.backend.replaces.clear()
    world.model.calls.clear()
    world.keepalives = 0


def rescan(world: World) -> list[VectorizeReport]:
    world.state.missed = True
    return world.run()


def test_orphans_before_between_and_after_the_documents_go(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pages of two documents: the orphans lie before the first page, inside
    # one, between two and after the last document.
    monkeypatch.setattr(vectorize, "CURSOR_SCAN", 2)
    world.ready(world.doc("c"), world.doc("e"), world.doc("g"), world.doc("i"))
    orphan(world, "a", "d", "f", "h", "z")
    reports = rescan(world)
    assert world.chunk_counts() == {"c": 1, "e": 1, "g": 1, "i": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)
    # Nothing was embedded for it, and the removed rows are reported.
    assert world.embedded_texts() == []
    assert sum(sum(r.written.values()) for r in reports) == 5


def test_orphans_go_when_no_document_is_left(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    world.backend.delete_rows(world.documents, ["a", "b"])
    rescan(world)
    assert world.chunk_counts() == {}
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_rescan_without_orphans_writes_nothing(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    deletes: list[Any] = []
    real = world.backend.delete_chunks

    def counted(table: Any, uids: Any) -> int:
        deletes.append(list(uids))
        return real(table, uids)

    world.backend.delete_chunks = counted  # type: ignore[method-assign]
    version = world.backend.refresh(world.chunks)
    reports = rescan(world)
    assert deletes == []
    assert world.backend.refresh(world.chunks) == version
    assert all(not report.written for report in reports)
    assert world.keepalives == 0


def test_chunks_of_a_failed_document_stay(world: World) -> None:
    # Its row is there: the old chunks stay until the new body is embedded,
    # which a document set aside after failures is still waiting for.
    world.ready(world.doc("a"), world.doc("b"))
    world.write(world.doc("a", 2))
    world.state.pending.pop("a")
    # Given up on the body it holds now (generation 2, so version 2).
    world.state.failed["a"] = ("embedding_failed", 2, BODY_CONTRACT)
    rescan(world)
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert world.generations() == {"a": gen(1), "b": gen(1)}
    assert world.embedded_texts() == []


def test_orphans_are_not_removed_without_the_lease(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    orphan(world, "x")
    world.lease = False
    world.state.missed = True
    report = world.tick()
    assert world.chunk_counts() == {"a": 1, "b": 1, "x": 1}
    # The scan did not pass them: it is not over.
    assert (world.state.state, world.state.scanning) == ("ready", True)
    assert not report.cursor_moved and not report.written
    world.lease = True
    world.run()
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_orphans_are_not_removed_when_the_keepalive_is_lost(world: World) -> None:
    world.ready(world.doc("a"))
    orphan(world, "x")
    world.keep_ok = False
    world.state.missed = True
    world.tick()
    assert world.chunk_counts() == {"a": 1, "x": 1}
    assert (world.state.state, world.state.scanning) == ("ready", True)
    assert world.keepalives == 1


def test_failed_removal_keeps_the_scan_open(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    orphan(world, "x")
    real = world.backend.delete_chunks

    def broken(*args: object, **kw: object) -> int:
        raise RuntimeError("the chunks table is unwell")

    world.backend.delete_chunks = broken  # type: ignore[method-assign]
    world.state.missed = True
    failures = world.state.after_apply_failures
    world.tick()
    assert (world.state.state, world.state.scanning) == ("ready", True)
    assert world.state.last_error == "RuntimeError"
    assert world.state.after_apply_failures == failures + 1
    # A tick that only failed again is no progress: the worker waits.
    report = world.tick()
    assert not report.progressed and not report.cursor_moved
    assert world.state.after_apply_failures == failures + 2
    # It is tried again with the next tick, without starting over.
    assert not world.state.missed
    world.backend.delete_chunks = real  # type: ignore[method-assign]
    world.run()
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_many_orphans_are_removed_over_several_ticks(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vectorize, "ORPHANS_PER_TICK", 2)
    world.ready(world.doc("a"))
    orphan(world, "v", "w", "x", "y", "z")
    deletes: list[list[str]] = []
    real = world.backend.delete_chunks

    def counted(table: Any, uids: Any) -> int:
        deletes.append(list(uids))
        return real(table, uids)

    world.backend.delete_chunks = counted  # type: ignore[method-assign]
    world.state.missed = True
    first = world.tick()
    # One write of a bounded size per tick; the worker goes on at once.
    assert deletes == [["v", "w"]]
    assert first.progressed and world.state.scanning
    world.run()
    assert deletes == [["v", "w"], ["x", "y"], ["z"]]
    assert world.chunk_counts() == {"a": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_orphan_that_was_waiting_is_forgotten(world: World) -> None:
    world.ready(world.doc("a"))
    orphan(world, "x")
    world.state.failed["x"] = "embedding_failed"
    rescan(world)
    assert "x" not in world.state.failed
    assert world.chunk_counts() == {"a": 1}


def test_reading_for_orphans_is_bounded_and_still_finds_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A big table was taken back to a small one: far more chunks without a
    # document than one read takes.
    monkeypatch.setattr(vectorize, "ORPHAN_ROWS", 2)
    world.ready(world.doc("a"))
    orphan(world, "s", "t", "u", "v", "w", "x", "y", "z")
    limits: list[int] = []
    real = world.backend.chunk_uids_between

    def counted(table: Any, **kw: Any) -> list[str]:
        limits.append(kw["limit"])
        found: list[str] = real(table, **kw)
        assert len(found) <= kw["limit"]
        return found

    world.backend.chunk_uids_between = counted  # type: ignore[method-assign]
    world.state.missed = True
    world.run()
    assert set(limits) == {2}
    assert world.chunk_counts() == {"a": 1}
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_cursor_waits_until_a_read_finds_no_orphan(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    orphan(world, "x")
    world.state.missed = True
    first = world.tick()
    # The orphan is gone, but a bounded read may have missed others: the
    # same stretch is read once more before the scan is over.
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert first.progressed and not first.cursor_moved
    assert (world.state.state, world.state.scanning) == ("ready", True)
    second = world.tick()
    assert second.cursor_moved and not world.state.scanning
