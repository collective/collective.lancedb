"""Which documents a tick takes (09-F2): it always moves on, and a large
document neither blocks those behind it nor is written in part."""

from __future__ import annotations

import pytest

from .conftest import World
from .conftest import body_of


def pending_world(world: World, first: int) -> World:
    """A document of ``first`` chunks, pending, with three small ones behind."""
    world.ready()
    world.write(
        world.doc("a-big", chunks=first),
        world.doc("b"),
        world.doc("c"),
        world.doc("d"),
    )
    return world


def done_per_tick(world: World) -> list[int]:
    return [report.done for report in world.run()][:-1]


def test_first_document_with_63_chunks(world: World) -> None:
    pending_world(world, 63)
    # One small document fits beside it (64 chunks); the next would not.
    assert done_per_tick(world) == [2, 2]
    assert world.backend.replaces == [["a-big", "b"], ["c", "d"]]
    assert world.chunk_counts() == {"a-big": 63, "b": 1, "c": 1, "d": 1}


def test_first_document_with_64_chunks(world: World) -> None:
    pending_world(world, 64)
    assert done_per_tick(world) == [1, 3]
    assert world.backend.replaces == [["a-big"], ["b", "c", "d"]]


def test_first_document_with_65_chunks_is_taken(world: World) -> None:
    pending_world(world, 65)
    # Over the tick's number of chunks, and taken all the same: otherwise
    # it would wait for ever, and block the documents behind it.
    assert done_per_tick(world) == [1, 3]
    assert world.chunk_counts()["a-big"] == 65
    assert world.embed_sizes[:3] == [32, 32, 1]


def test_first_document_with_256_chunks_is_taken(world: World) -> None:
    pending_world(world, 256)
    assert done_per_tick(world) == [1, 3]
    assert world.chunk_counts()["a-big"] == 256
    # Written whole, in one write.
    assert world.backend.replaces[0] == ["a-big"]
    assert world.state.truncated_docs == 0


def test_document_over_256_chunks_is_truncated_and_counted(world: World) -> None:
    world.ready()
    world.write(world.doc("a-huge", body=body_of(300)), world.doc("b"))
    assert done_per_tick(world) == [1, 1]
    # Cut at the limit, said so, and the document behind it is not blocked.
    assert world.chunk_counts() == {"a-huge": 256, "b": 1}
    assert world.state.truncated_docs == 1
    assert not world.state.is_unreflected("a-huge")


def test_second_document_that_would_exceed_64_waits_for_next_tick(world: World) -> None:
    world.ready()
    world.write(world.doc("a", chunks=40), world.doc("b", chunks=30), world.doc("c"))
    report = world.tick()
    # "b" does not fit, and "c" does not jump the queue.
    assert report.done == 1
    assert world.backend.replaces == [["a"]]
    assert dict(world.state.pending) == {"b": 0, "c": 0}
    assert world.tick().done == 2
    assert world.chunk_counts() == {"a": 40, "b": 30, "c": 1}


def test_at_most_eight_documents_per_tick(world: World) -> None:
    world.ready()
    world.write(*(world.doc(f"d{number:02d}") for number in range(11)))
    assert done_per_tick(world) == [8, 3]


def test_cursor_takes_at_least_one_document_per_tick_while_building(
    world: World,
) -> None:
    world.write(*(world.doc(f"old{number}") for number in range(5)), tell=False)
    ticks = 0
    while world.state.state != "ready":
        ticks += 1
        assert ticks <= 6, "the building scan is starved by the pending documents"
        # Eight new documents every tick: enough to fill it on their own.
        world.write(
            *(world.doc(f"new{ticks:02d}-{number}", chunks=8) for number in range(8))
        )
        report = world.tick()
        assert report.cursor_moved
    # The first batch arrived before vector search was on, so the scan has
    # those eight documents to embed as well as the five old ones.
    assert ticks >= 5
    assert {uid for uid in world.chunk_counts() if uid.startswith("old")} == {
        f"old{number}" for number in range(5)
    }


def test_cursor_advances_when_nothing_needs_embedding(world: World) -> None:
    world.ready(*(world.doc(f"d{number:02d}") for number in range(30)))
    world.state.missed = True
    world.write(*(world.doc(f"p{number}", chunks=8) for number in range(8)))
    report = world.tick()
    # The scan had nothing to embed and ran to the end beside a full tick
    # of pending documents.
    assert (report.done, report.skipped) == (8, 30)
    assert report.cursor_moved
    assert world.state.state == "ready"


def test_scan_reads_at_most_500_documents_per_tick(world: World) -> None:
    world.ready(*(world.doc(f"d{number:04d}", body="x") for number in range(520)))
    world.state.missed = True
    first = world.tick()
    # The read stopped at 500 rows: the last uid is read again, whole, by
    # the next tick.
    assert (first.skipped, first.cursor_moved) == (499, True)
    assert (world.state.state, world.state.scanning) == ("ready", True)
    assert world.state.cursor_uid == "d0498"
    second = world.tick()
    assert second.skipped == 21
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_must_take_documents_ignore_the_time_limit(world: World) -> None:
    world.write(world.doc("old1", chunks=2), world.doc("old2", chunks=2), tell=False)
    world.tick()  # enables; the scan embeds both
    world.state.missed = True
    world.write(world.doc("old1", 2, chunks=2), tell=False)
    world.write(world.doc("p1", chunks=40), world.doc("p2"))
    world.seconds_per_call = 10.0
    report = world.tick()
    # The tick is over its time after the first call. The first pending
    # document and the first document of the scan are embedded all the same;
    # the second pending document waits.
    assert report.done == 2
    assert world.backend.replaces[-1] == ["p1", "old1"]
    assert dict(world.state.pending) == {"p2": 0}
    assert world.state.state == "ready"


def test_embed_calls_are_at_most_32_chunks_even_inside_a_document(world: World) -> None:
    world.ready()
    world.write(world.doc("a", chunks=70))
    world.tick()
    assert world.embed_sizes == [32, 32, 6]
    # The write is not cut: one write with all 70 chunks.
    assert world.backend.replaces == [["a"]]
    assert world.chunk_counts() == {"a": 70}


def test_document_in_progress_is_finished_after_time_limit(world: World) -> None:
    world.ready()
    world.write(
        world.doc("a", chunks=16), world.doc("b", chunks=40), world.doc("c", chunks=8)
    )
    world.seconds_per_call = 6.0
    report = world.tick()
    # The first call holds all of "a" and part of "b"; "b" is finished,
    # "c" is not begun.
    assert world.embed_sizes == [32, 24]
    assert report.done == 2
    assert world.chunk_counts() == {"a": 16, "b": 40}
    assert dict(world.state.pending) == {"c": 0}


def test_no_new_call_after_time_limit(world: World) -> None:
    world.ready()
    world.write(*(world.doc(f"d{number}", chunks=32) for number in range(2)))
    world.seconds_per_call = 5.5
    world.tick()
    # Each document fills a call; after the first the time is up.
    assert world.embed_sizes == [32]
    world.seconds_per_call = 0.0
    world.tick()
    assert world.embed_sizes == [32, 32]


@pytest.mark.parametrize("seconds", [4.9, 5.0])
def test_time_up_to_the_limit_does_not_stop_the_tick(
    world: World, seconds: float
) -> None:
    world.ready()
    world.write(*(world.doc(f"d{number}", chunks=32) for number in range(2)))
    world.seconds_per_call = seconds
    assert world.tick().done == 2


def test_time_limit_does_not_drop_documents(world: World) -> None:
    world.ready()
    world.write(*(world.doc(f"d{number}", chunks=16) for number in range(8)))
    world.seconds_per_call = 6.0
    reports = world.run()
    # Slow calls only spread the work over more ticks.
    assert [report.done for report in reports] == [2, 2, 2, 2, 0]
    assert world.chunk_counts() == {f"d{number}": 16 for number in range(8)}
    assert len(world.state.pending) == 0
    assert all(not report.failed for report in reports)
