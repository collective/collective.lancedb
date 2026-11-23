"""``truncated_docs`` is the number of documents whose chunks are cut at the
chunk limit now: kept as a set of uids in the site's record."""

from __future__ import annotations

from collective.lancedb.vector.state import TRUNCATED
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.vectorize import finish_rebuild
from collective.lancedb.vector.vectorize import schedule_rebuild

from .conftest import World
from .conftest import body_of

BIG = 257


def rebuild(world: World) -> None:
    assert schedule_rebuild(world.state, None) == (True, "scheduled")
    assert finish_rebuild(world.context(), world.backend, lease_ok=lambda: True)
    world.run()


def test_a_cut_document_counts_once(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)), world.doc("small"))
    world.run()
    assert world.state.truncated_docs == 1
    assert world.state.truncated_uids() == ["big"]
    # Embedded again with the same cut: still one document.
    world.write(world.doc("big", 2, body=body_of(BIG + 1)))
    world.run()
    assert world.state.truncated_docs == 1


def test_a_document_embedded_again_without_a_cut_leaves_the_count(
    world: World,
) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.write(world.doc("big", 2, body=body_of(3)))
    world.run()
    assert world.chunk_counts() == {"big": 3}
    assert world.state.truncated_docs == 0


def test_a_deleted_document_leaves_the_count(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.write(world.gone("big", 2))
    world.run()
    assert world.state.truncated_docs == 0


def test_chunks_removed_for_a_new_permission_leave_the_count(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.backend.fail_replace = {"big"}
    world.write(world.doc("big", 2, body=body_of(BIG)))
    world.tick()
    assert world.state.is_unreflected("big")
    # The old cut chunks go with the permission update.
    world.write(world.acl("big", 3, "Editor"))
    assert world.chunk_counts() == {}
    assert world.state.truncated_docs == 0


def test_building_the_vectors_again_starts_from_none(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.state.schedule_reset()
    assert world.state.truncated_docs == 0


def test_a_cut_document_is_counted_again_after_a_rebuild(world: World) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    rebuild(world)
    assert world.state.truncated_docs == 1


def test_a_document_that_is_not_cut_is_not_kept(world: World) -> None:
    world.ready(world.doc("a", chunks=256), world.doc("b"))
    assert world.chunk_counts() == {"a": 256, "b": 1}
    assert world.state.truncated_docs == 0


def old_record(world: World) -> None:
    """A record made before the uids were kept: a running count instead."""
    del world.state._record[TRUNCATED]
    world.state._record["truncated_docs"] = 5


def test_an_old_record_shows_no_count_and_its_tick_works(world: World) -> None:
    world.ready()
    old_record(world)
    world.write(world.doc("big", body=body_of(BIG)), world.doc("small"))
    world.run()
    assert world.chunk_counts() == {"big": 256, "small": 1}
    # Not counted yet: the old total is not the number cut now.
    assert world.state.truncated_docs is None
    assert world.state.truncated_uids() == []


def test_an_old_record_counts_after_the_vectors_are_built_again(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)))
    old_record(world)
    rebuild(world)
    assert world.state.truncated_docs == 1
    assert "truncated_docs" not in world.state._record


def test_a_first_build_counts_from_nothing() -> None:
    from collective.lancedb.vector.state import new_record

    record = new_record()
    del record[TRUNCATED]
    state = VectorState(record)
    assert state.truncated_docs is None
    # The first build of an old site's absent table starts keeping them.
    state.start_building(World().contract, epoch=1)
    assert state.truncated_docs == 0
