"""A document given up is tried again when its row is another body.

A failed uid keeps the body version and contract number of the documents
row that failed. The comparison passes it over while the row is the
same, and makes it pending again (with a fresh count) once the row is
another body: going back to a table and forward again changes the row
without a write, so no hook makes the uid pending (spec 11, 4.9.2,
M4-4, M4-4b). Run on the fake backend and on LanceDB.
"""

from __future__ import annotations

import dataclasses

from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import new_record
from collective.lancedb.vector.vectorize import MAX_ATTEMPTS

from .both import world  # noqa: F401
from .conftest import SITE
from .conftest import World

FAILING = "poison text"


def versioned(record: DocumentRecord, version: int) -> DocumentRecord:
    return dataclasses.replace(record, body_version=version, body_contract=1)


def give_up(world: World) -> None:  # noqa: F811
    for _ in range(MAX_ATTEMPTS):
        world.tick()


def compare(world: World) -> None:  # noqa: F811
    world.state.missed = True
    world.run()


def test_failed_keeps_the_numbers_of_the_row(world: World) -> None:  # noqa: F811
    world.ready()
    world.write(versioned(world.doc("a", body=FAILING), 7))
    give_up(world)
    assert "a" in world.state.failed
    assert world.state.failed_numbers("a") == (7, 1)


def test_success_after_a_write_leaves_nothing_behind(world: World) -> None:  # noqa: F811
    # M4-4.
    world.ready()
    world.write(versioned(world.doc("a", body=FAILING), 7))
    give_up(world)
    world.write(versioned(world.doc("a", 2, body="a body that embeds"), 8))
    world.run()
    assert ("a" in world.state.pending, "a" in world.state.failed) == (False, False)
    assert world.chunk_counts() == {"a": 1}
    calls = len(world.model.calls)
    compare(world)
    assert len(world.model.calls) == calls  # not embedded again
    world.write(world.acl("a", 3, "Editor"))
    world.run()
    assert world.chunk_counts("Editor") == {"a": 1}


def test_going_forward_again_tries_the_other_body(world: World) -> None:  # noqa: F811
    # M4-4b: the newer table has B, the one taken back has A. Vector
    # search fails on A; going forward to B again is no write.
    world.ready()
    newer = world.documents
    before = documents_table_name(SITE + "-before")
    world.backend.ensure_table(before)
    world.write(versioned(world.doc("a", 2, body="the body b"), 2), tell=False)
    world.documents = before
    world.write(versioned(world.doc("a", 1, body=FAILING), 1), tell=False)
    world.state.add_pending("a")
    give_up(world)
    assert world.state.failed_numbers("a") == (1, 1)

    # Staying on A: the comparisons pass it over, the count is not reset.
    attempts = len(world.model.calls)
    compare(world)
    compare(world)
    assert len(world.model.calls) == attempts
    assert "a" in world.state.failed and "a" not in world.state.pending

    # Forward to B: the comparison alone makes it pending, and it embeds.
    world.documents = newer
    compare(world)
    assert ("a" in world.state.pending, "a" in world.state.failed) == (False, False)
    assert world.chunk_counts() == {"a": 1}
    assert world.embedded_texts()[-1] == "the body b"


def test_an_old_failed_value_reads_as_without_numbers() -> None:
    # Records written before the numbers: the stage alone.
    state = VectorState(new_record())
    state.failed["a"] = "embedding_failed"
    assert state.failed_numbers("a") == (None, None)
    assert state.failed_numbers("b") is None


def test_success_removes_the_uid_from_failed_too() -> None:
    state = VectorState(new_record())
    state.pending["a"] = 0
    state.failed["a"] = ("embedding_failed", 1, 1)
    state.embedded("a")
    assert ("a" in state.pending, "a" in state.failed) == (False, False)
