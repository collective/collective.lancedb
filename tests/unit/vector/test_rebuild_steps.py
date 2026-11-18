"""Rebuilding the chunks table in two steps (the action vector_rebuild)."""

from __future__ import annotations

import dataclasses

import pytest

from collective.lancedb import reasons
from collective.lancedb.vector.vectorize import finish_rebuild
from collective.lancedb.vector.vectorize import schedule_rebuild

from .conftest import DIMENSION
from .conftest import World

BLOCKERS = [
    reasons.VECTOR_NOT_INSTALLED,
    reasons.VECTOR_DISABLED,
    reasons.EMBEDDING_UNAVAILABLE,
]


def finish(world: World) -> tuple[bool, str] | None:
    return finish_rebuild(world.context(), world.backend, lease_ok=lambda: world.lease)


def test_first_step_only_writes_the_record(world: World) -> None:
    world.ready(world.doc("a", chunks=2), world.doc("b"))
    world.write(world.doc("c"))
    world.state.note_failure("x", "embedding_failed", limit=1)
    version = world.backend.refresh(world.chunks)
    assert schedule_rebuild(world.state, None) == (True, "scheduled")
    assert world.state.reset_pending
    assert world.state.state == "building"
    assert world.state.contract is None
    assert (len(world.state.pending), len(world.state.failed)) == (0, 0)
    assert world.state.cursor_uid == ""
    # The old chunks are still there: should this step's commit be lost,
    # nothing was destroyed.
    assert world.backend.refresh(world.chunks) == version
    assert world.chunk_counts() == {"a": 2, "b": 1}


@pytest.mark.parametrize("blocker", BLOCKERS)
def test_first_step_is_refused_when_nothing_can_be_embedded(
    world: World, blocker: str
) -> None:
    world.ready(world.doc("a"))
    assert schedule_rebuild(world.state, blocker) == (False, blocker)
    assert not world.state.reset_pending
    assert world.state.state == "ready"
    assert world.state.contract == world.contract


def test_mismatch_and_unbuilt_tables_do_not_stop_a_rebuild(world: World) -> None:
    # They are what the rebuild is for.
    world.ready(world.doc("a"))
    world.state.start_building(
        dataclasses.replace(world.contract, model_id="another/model"), epoch=1
    )
    assert schedule_rebuild(world.state, None) == (True, "scheduled")


def test_tick_does_not_embed_between_the_steps(world: World) -> None:
    world.ready(world.doc("a"))
    schedule_rebuild(world.state, None)
    world.write(world.doc("b"))
    # Noted as pending, but nothing is written to a table about to go.
    assert dict(world.state.pending) == {"b": 0}
    assert not world.tick().progressed
    assert world.embed_sizes == []


def test_second_step_empties_the_table_and_starts_over(world: World) -> None:
    world.ready(world.doc("a", chunks=2), world.doc("b"))
    schedule_rebuild(world.state, None)
    world.epoch = 4
    assert finish(world) == (True, "done")
    assert world.chunk_counts() == {}
    assert not world.state.reset_pending
    assert world.state.state == "building"
    assert world.state.contract == world.contract
    assert world.state.cursor_uid == ""
    assert world.state.epoch_seen == 4
    # The ticks after it embed everything again.
    world.run()
    assert world.state.state == "ready"
    assert world.chunk_counts() == {"a": 2, "b": 1}


def test_second_step_takes_the_dimension_of_the_configured_model(world: World) -> None:
    world.ready(world.doc("a"))
    schedule_rebuild(world.state, None)
    world.contract = dataclasses.replace(
        world.contract, model_id="another/model", dimension=DIMENSION + 4
    )
    assert finish(world) == (True, "done")
    assert world.state.contract == world.contract
    # The table was made anew for the other dimension.
    assert world.backend.ensure_chunks_table(world.chunks, DIMENSION + 4) is False


@pytest.mark.parametrize("blocker", BLOCKERS)
def test_second_step_waits_while_nothing_can_be_embedded(
    world: World, blocker: str
) -> None:
    # The lease may have moved to a process without the library or threads.
    world.ready(world.doc("a"))
    schedule_rebuild(world.state, None)
    version = world.backend.refresh(world.chunks)
    world.blocker = blocker
    assert finish(world) == (False, blocker)
    assert world.state.reset_pending
    assert world.state.contract is None
    assert world.backend.refresh(world.chunks) == version
    assert world.chunk_counts() == {"a": 1}
    world.blocker = None
    assert finish(world) == (True, "done")


def test_second_step_needs_the_lease(world: World) -> None:
    world.ready(world.doc("a"))
    schedule_rebuild(world.state, None)
    world.lease = False
    assert finish(world) is None
    assert world.state.reset_pending
    assert world.chunk_counts() == {"a": 1}


def test_second_step_is_refused_for_an_unknown_model(world: World) -> None:
    world.ready(world.doc("a"))
    schedule_rebuild(world.state, None)
    world.contract = None  # type: ignore[assignment]
    assert finish(world) == (False, reasons.EMBEDDING_UNAVAILABLE)
    assert world.state.reset_pending


def test_rebuild_resumes_from_reset_when_contract_missing(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    schedule_rebuild(world.state, None)
    # The second step emptied the table, and its commit was lost: the
    # record still says "reset pending" and has no contract.
    world.backend.reset_chunks_table(world.chunks, DIMENSION)
    assert world.state.reset_pending and world.state.contract is None
    assert finish(world) == (True, "done")
    world.run()
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert world.state.state == "ready"


def test_nothing_to_finish_without_a_scheduled_rebuild(world: World) -> None:
    world.ready(world.doc("a"))
    assert finish(world) is None
    assert world.chunk_counts() == {"a": 1}


def test_rebuild_of_a_site_that_never_had_chunks(world: World) -> None:
    world.write(world.doc("a"), tell=False)
    assert schedule_rebuild(world.state, None) == (True, "scheduled")
    assert finish(world) == (True, "done")
    world.run()
    assert world.chunk_counts() == {"a": 1}
