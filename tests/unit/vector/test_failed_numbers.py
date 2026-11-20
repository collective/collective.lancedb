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

import pytest

from collective.lancedb.backend.chunks import chunk_row
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import new_record
from collective.lancedb.vector.vectorize import MAX_ATTEMPTS

from .both import raw_rows
from .both import world  # noqa: F401
from .conftest import DIMENSION
from .conftest import NOW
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


def failed_on_a(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> str:
    """M4-4b with the uid's rows such that its chunk set cannot be judged:
    its documents rows duplicated, or its chunks filling a read alone. The
    scan is left on the table of before (A, failed); the newer table (B)
    is returned."""
    world.ready()
    newer = world.documents
    before = documents_table_name(SITE + "-before")
    world.backend.ensure_table(before)
    body_b = versioned(world.doc("a", 2, body="the body b"), 2)
    world.write(body_b, tell=False)
    world.documents = before
    body_a = versioned(world.doc("a", 1, body=FAILING), 1)
    world.write(body_a, tell=False)
    world.state.add_pending("a")
    give_up(world)
    assert world.state.failed_numbers("a") == (1, BODY_CONTRACT)
    if how == "duplicated":
        raw_rows(world, before, [document_row(body_a, NOW)] * 2)
        # Beside B, an older copy with the input that failed: only the
        # newest row tells the present input.
        raw_rows(
            world,
            newer,
            [document_row(body_b, NOW), document_row(body_a, NOW)],
        )
    else:
        monkeypatch.setattr(vectorize, "CHUNK_KEY_ROWS", 4)
        world.backend.ensure_chunks_table(world.chunks, DIMENSION)
        row = ChunkRow(
            "a",
            body_a.generation,
            0,
            0,
            1,
            [1.0] + [0.0] * (DIMENSION - 1),
            body_a.filters,
            body_version=1,
            body_contract=BODY_CONTRACT,
            chunk_total=1,
        )
        raw_rows(world, world.chunks, [chunk_row(SITE, row)] * 5)
    return newer


@pytest.mark.parametrize("how", ["duplicated", "saturated"])
def test_a_failed_uid_that_cannot_be_judged_still_tries_the_other_body(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    # Codex F5: the comparison of the failed input with the present row
    # does not depend on whether the chunk set can be judged.
    newer = failed_on_a(world, monkeypatch, how)
    world.documents = newer
    compare(world)
    assert ("a" in world.state.pending, "a" in world.state.failed) == (False, False)
    assert world.embedded_texts()[-1] == "the body b"


@pytest.mark.parametrize("how", ["duplicated", "saturated"])
def test_a_failed_uid_that_cannot_be_judged_stays_on_the_same_body(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    failed_on_a(world, monkeypatch, how)
    attempts = len(world.model.calls)
    compare(world)
    compare(world)
    assert len(world.model.calls) == attempts
    assert "a" in world.state.failed and "a" not in world.state.pending
