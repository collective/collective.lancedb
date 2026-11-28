"""One tick of embedding: what is embedded, written and reported."""

from __future__ import annotations

from typing import Any

import pytest
from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector.vectorize import MAX_ATTEMPTS

from .conftest import DIMENSION
from .conftest import World
from .conftest import gen


def test_enabling_creates_the_table_and_starts_building(world: World) -> None:
    world.write(world.doc("a"), world.doc("b"), tell=False)
    assert world.state.state == "absent"
    report = world.tick()
    assert world.backend.table_exists(world.chunks)
    assert report.state_changed
    assert world.state.contract == world.contract
    assert world.state.epoch_seen == 1
    # The same tick goes on to embed, and two documents end the scan.
    assert report.done == 2
    assert world.state.state == "ready"
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert report.written == {world.chunks: 2}
    assert report.progressed


def test_one_embed_call_per_tick(world: World) -> None:
    world.ready()
    world.write(
        world.doc("a", chunks=2), world.doc("b", chunks=2), world.doc("c", chunks=2)
    )
    report = world.tick()
    assert report.done == 3
    # Six chunks of three documents: one call to the model.
    assert world.embed_sizes == [6]


def test_one_chunk_write_per_tick(world: World) -> None:
    world.ready()
    world.write(world.doc("a", chunks=2), world.doc("b"), world.doc("c", chunks=3))
    world.tick()
    assert world.backend.replaces == [["a", "b", "c"]]
    assert world.chunk_counts() == {"a": 2, "b": 1, "c": 3}
    assert len(world.state.pending) == 0


def test_chunks_carry_the_document_position_generation_and_filters(
    world: World,
) -> None:
    world.ready()
    body = "one two three four five six"
    world.write(world.doc("a", 7, body=body, acl=("Editor",)))
    world.tick()
    hits = world.hits("Editor")
    assert [(hit.chunk_index, hit.source_start, hit.source_end) for hit in hits] == [
        (0, 0, 18),
        (1, 19, 27),
    ]
    assert {hit.generation for hit in hits} == {gen(7)}
    assert world.hits("Anonymous") == []
    assert world.embedded_texts() == ["one two three four", "five six"]


def test_same_generation_is_skipped(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"), world.doc("c"))
    world.state.missed = True
    report = world.tick()
    # The rescan found every document up to date: nothing was embedded.
    assert (report.done, report.skipped) == (0, 3)
    assert world.embed_sizes == []
    assert world.backend.replaces == []
    assert world.backend.body_reads == []
    assert report.cursor_moved and report.state_changed
    assert world.state.state == "ready"


def test_missing_document_row_deletes_chunks(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    # The row went away without the vector side being told.
    world.backend.delete_rows(world.documents, ["a"])
    world.state.add_pending("a")
    report = world.tick()
    assert report.done == 1
    assert world.chunk_counts() == {"b": 1}
    assert not world.state.is_unreflected("a")
    assert world.embed_sizes == []


def test_failure_is_classified_by_stage(world: World) -> None:
    world.ready()
    world.backend.fail_replace = {"w"}
    world.write(
        world.doc("c", body="unsplittable text"),
        world.doc("e", body="some poison here"),
        world.doc("ok"),
        world.doc("w"),
    )
    report = world.tick()
    # By the step that failed: the three steps raise the same exception type.
    assert report.failed == {
        "c": "chunking_failed",
        "e": "embedding_failed",
        "w": "chunk_write_failed",
    }
    assert report.done == 1
    assert world.chunk_counts() == {"ok": 1}
    assert dict(world.state.pending) == {"c": 1, "e": 1, "w": 1}


def test_batch_failure_isolates_bad_document(world: World) -> None:
    world.ready()
    world.write(
        world.doc("a", chunks=2), world.doc("b", body="a poison pill"), world.doc("c")
    )
    report = world.tick()
    assert report.failed == {"b": "embedding_failed"}
    assert report.done == 2
    assert world.chunk_counts() == {"a": 2, "c": 1}
    # The shared call failed; then each document on its own.
    assert world.embed_sizes == [4, 2, 1, 1]


def test_failed_after_max_attempts_stops_trying(world: World) -> None:
    world.ready()
    world.write(world.doc("bad", body="pure poison"), world.doc("good"))
    reports = world.run()
    assert len(reports) == MAX_ATTEMPTS + 1
    assert dict(world.state.failed) == {"bad": ("embedding_failed", 1, BODY_CONTRACT)}
    assert len(world.state.pending) == 0
    world.embed_sizes.clear()
    # Given up: later ticks do not try it again.
    assert not world.tick().progressed
    assert world.embed_sizes == []


def test_no_write_without_lease(world: World) -> None:
    world.ready()
    world.write(world.doc("a"), world.doc("b"))
    world.lease = False
    report = world.tick()
    assert world.backend.replaces == []
    assert world.chunk_counts() == {}
    assert (report.done, report.written) == (0, {})
    assert not report.progressed
    # Nothing is lost: the next holder of the lease embeds them.
    assert dict(world.state.pending) == {"a": 0, "b": 0}
    world.lease = True
    assert world.tick().done == 2


def test_no_write_when_keepalive_is_lost_during_embedding(world: World) -> None:
    world.ready()
    world.write(world.doc("a"), world.doc("b"))

    def lose() -> None:
        world.keep_ok = False

    world.after_call[1] = lose
    report = world.tick()
    assert world.embed_sizes == [2]
    assert world.backend.replaces == []
    assert (report.done, report.progressed) == (0, False)
    assert dict(world.state.pending) == {"a": 0, "b": 0}


def test_cursor_does_not_move_when_the_write_is_refused(world: World) -> None:
    world.write(world.doc("a"), world.doc("b"), tell=False)
    world.lease = False
    report = world.tick()
    assert world.state.state == "building"
    assert world.state.cursor_uid == ""
    assert not report.cursor_moved
    world.lease = True
    world.run()
    assert world.chunk_counts() == {"a": 1, "b": 1}


def test_embedding_runs_inside_keepalive(world: World) -> None:
    world.ready()
    world.write(world.doc("a", chunks=40))
    world.tick()
    assert world.embed_sizes == [32, 8]
    assert world.calls_outside_keepalive == 0
    assert world.keepalives == 1
    # A tick with nothing to embed does not start one.
    assert not world.tick().progressed
    assert world.keepalives == 1


def test_held_site_does_nothing(world: World) -> None:
    world.write(world.doc("a"), tell=False)
    world.writes_held = True
    report = world.tick()
    assert not report.progressed
    assert report.unavailable is None
    assert world.state.state == "absent"
    assert not world.backend.table_exists(world.chunks)
    world.writes_held = False
    world.ready()
    world.write(world.doc("b"))
    world.writes_held = True
    assert world.tick().done == 0
    assert world.embed_sizes == []
    assert dict(world.state.pending) == {"b": 0}


def test_filter_update_does_not_embed(world: World) -> None:
    world.ready(world.doc("a", chunks=2))
    world.write(world.acl("a", 2, "Editor"))
    report = world.tick()
    assert world.embed_sizes == []
    assert (report.done, report.progressed) == (0, False)
    assert world.chunk_counts("Editor") == {"a": 2}
    assert world.chunk_counts("Anonymous") == {}


def test_filter_update_moves_chunk_generation(world: World) -> None:
    world.ready(world.doc("a", chunks=2))
    world.write(world.acl("a", 2, "Editor"))
    assert world.generations() == {"a": gen(2)}
    # So a later rescan finds the document up to date.
    world.state.missed = True
    report = world.tick()
    assert (report.done, report.skipped) == (0, 1)


def test_time_limit_writes_what_is_done(world: World) -> None:
    world.ready()
    world.write(*(world.doc(uid, chunks=16) for uid in "abcd"))
    world.seconds_per_call = 6.0
    report = world.tick()
    # After the first call the tick is over its time: c and d are not begun.
    assert world.embed_sizes == [32]
    assert report.done == 2
    assert world.chunk_counts() == {"a": 16, "b": 16}
    assert dict(world.state.pending) == {"c": 0, "d": 0}


@pytest.mark.parametrize(
    "blocker",
    [
        reasons.VECTOR_NOT_INSTALLED,
        reasons.VECTOR_DISABLED,
        reasons.EMBEDDING_UNAVAILABLE,
    ],
)
def test_blocked_tick_reports_why_and_keeps_the_pending(
    world: World, blocker: str
) -> None:
    world.ready()
    world.write(world.doc("a"))
    world.blocker = blocker
    report = world.tick()
    assert report.unavailable == blocker
    assert not report.progressed
    assert world.embed_sizes == []
    assert dict(world.state.pending) == {"a": 0}
    assert world.state.state == "ready"


@pytest.mark.parametrize(
    "blocker",
    [
        reasons.VECTOR_NOT_INSTALLED,
        reasons.VECTOR_DISABLED,
        reasons.EMBEDDING_UNAVAILABLE,
    ],
)
def test_blocker_is_asked_first_whatever_the_state(world: World, blocker: str) -> None:
    # A table that is being built is the search's reason to refuse, not the
    # worker's question: the worker asks whether it can embed, and first.
    world.write(*(world.doc(f"d{number:02d}") for number in range(20)), tell=False)
    world.tick()
    assert world.state.state == "building"
    cursor = world.state.cursor_uid
    world.write(world.doc("edited", 2))
    world.embed_sizes.clear()
    world.blocker = blocker
    report = world.tick()
    assert report.unavailable == blocker
    assert not report.progressed
    assert world.embed_sizes == []
    assert (world.state.state, world.state.cursor_uid) == ("building", cursor)
    assert "edited" in world.state.pending
    # With the block gone it goes on where it was.
    world.blocker = None
    world.run()
    assert world.state.state == "ready"
    assert len(world.state.pending) == 0


def test_blocked_tick_does_not_enable(world: World) -> None:
    world.write(world.doc("a"), tell=False)
    world.blocker = reasons.VECTOR_DISABLED
    world.tick()
    assert world.state.state == "absent"
    assert not world.backend.table_exists(world.chunks)


def test_tick_does_not_load_the_model_itself(world: World) -> None:
    world.write(world.doc("a"), tell=False)
    world.model.engine_state = "not_loaded"
    report = world.tick()
    # Enabled in this tick, but nothing can be embedded yet: the worker
    # must wait, not loop.
    assert world.state.state == "building"
    assert report.state_changed
    assert report.unavailable == reasons.EMBEDDING_UNAVAILABLE
    assert not report.progressed
    assert world.model.preloads == 1
    assert world.embed_sizes == []
    world.model.engine_state = "loading"
    assert world.tick().unavailable == reasons.EMBEDDING_UNAVAILABLE
    world.model.engine_state = "loaded"
    assert world.tick().done == 1


def test_other_model_than_recorded_is_not_embedded(world: World) -> None:
    world.ready(world.doc("a"))
    world.write(world.doc("b"))
    import dataclasses

    world.contract = dataclasses.replace(world.contract, model_id="another/model")
    report = world.tick()
    # Vectors of two models are never mixed in one table.
    assert report.unavailable == reasons.MODEL_MISMATCH
    assert world.embed_sizes == []
    assert dict(world.state.pending) == {"b": 0}
    assert world.state.contract != world.contract


def test_unknown_model_is_unavailable(world: World) -> None:
    world.contract = None  # type: ignore[assignment]
    assert world.tick().unavailable == reasons.EMBEDDING_UNAVAILABLE
    assert world.state.state == "absent"


def test_pending_reset_is_not_embedded_into(world: World) -> None:
    world.ready()
    world.write(world.doc("a"))
    world.state.reset_pending = True
    assert not world.tick().progressed
    assert world.embed_sizes == []


def test_conflict_error_is_not_swallowed(world: World) -> None:
    world.ready()
    world.write(world.doc("a"))

    replace = world.backend.replace_chunk_sets
    calls = []

    def conflict_once(*args: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise ConflictError()
        return replace(*args, **kw)

    world.backend.replace_chunk_sets = conflict_once  # type: ignore[method-assign]
    # Not taken for a failed write and tried again set by set: it is left
    # to the transaction's retry.
    with pytest.raises(ConflictError):
        world.tick()
    assert len(calls) == 1


def test_document_without_text_gets_no_chunks(world: World) -> None:
    world.ready(world.doc("a"))
    world.write(world.doc("a", 2, body="   "))
    report = world.tick()
    assert report.done == 1
    assert world.chunk_counts() == {}
    assert world.embed_sizes == []
    assert not world.state.is_unreflected("a")


def test_vectors_have_the_table_dimension(world: World) -> None:
    world.ready(world.doc("a"))
    assert world.state.contract is not None
    assert world.state.contract.dimension == DIMENSION
