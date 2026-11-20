"""Chunks carry the body version of the document row they were cut from.

A chunk set is made from one documents row read back by the tick; its
body version and contract number are copied from that row, never looked
up elsewhere, and ``chunk_total`` is the number of rows of the set
(spec 11, 4.7). An ACL change rewrites the filter columns of the chunks
and leaves the numbers as they were (W-8). Run on the fake backend and on
LanceDB.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.schema import documents_table_name

from .both import world  # noqa: F401
from .conftest import SITE
from .conftest import World


def versioned(record: DocumentRecord, version: int, contract: int) -> DocumentRecord:
    return dataclasses.replace(record, body_version=version, body_contract=contract)


def numbers(world: World) -> dict[str, set[tuple[Any, Any, Any]]]:  # noqa: F811
    """uid -> the (body_version, body_contract, chunk_total) of its chunks."""
    backend: Any = world.backend
    if isinstance(backend, FakeBackend):
        rows = backend._chunks(world.chunks)[0].rows
    else:
        backend.refresh(world.chunks)
        rows = backend._rows(backend._handle(world.chunks), "uid IS NOT NULL")
    found: dict[str, set[tuple[Any, Any, Any]]] = {}
    for row in rows:
        found.setdefault(row["uid"], set()).add(
            (row["body_version"], row["body_contract"], row["chunk_total"])
        )
    return found


def test_chunks_copy_the_numbers_of_their_document_row(world: World) -> None:  # noqa: F811
    world.ready()
    world.write(
        versioned(world.doc("a", chunks=3), 41, 2),
        versioned(world.doc("b", chunks=1), 77, 2),
    )
    world.tick()
    # Each set has the numbers of its own row; the size is that of the set.
    assert numbers(world) == {"a": {(41, 2, 3)}, "b": {(77, 2, 1)}}
    assert {(hit.uid, hit.body_version, hit.body_contract) for hit in world.hits()} == {
        ("a", 41, 2),
        ("b", 77, 2),
    }


def test_a_row_without_numbers_gives_chunks_without_them(world: World) -> None:  # noqa: F811
    # Rows written before the columns existed: the chunks say so too, and
    # the reader decides about them (they are not given a number).
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.backend.rows import document_row

    from .both import raw_rows

    world.ready()
    # Written as code from before the columns wrote it (a write today
    # refuses a record without its numbers): a raw row, then the work.
    row = document_row(world.doc("a", chunks=2), datetime.now(UTC))
    row["body_version"] = None
    row["body_contract"] = None
    raw_rows(world, world.documents, [row])
    world.state.add_pending("a")
    world.tick()
    assert numbers(world) == {"a": {(None, None, 2)}}


def test_chunks_follow_the_documents_table_they_read(world: World) -> None:  # noqa: F811
    # A writer that still holds the documents table of before a switch
    # writes chunks of that table's row, with that row's number, so that
    # readers of the current number can tell them apart (W-5).
    world.ready()
    current = world.documents
    before = documents_table_name(SITE + "-before")
    world.backend.ensure_table(before)
    world.documents = before
    world.write(versioned(world.doc("a", 1, chunks=2), 5, 2), tell=False)
    world.documents = current
    world.write(versioned(world.doc("a", 1, chunks=3), 6, 2), tell=False)

    world.state.add_pending("a")
    world.tick()
    assert numbers(world) == {"a": {(6, 2, 3)}}

    # The old writer comes after: its chunks keep the old row's number.
    world.documents = before
    world.state.add_pending("a")
    world.tick()
    assert numbers(world) == {"a": {(5, 2, 2)}}


def test_an_acl_change_keeps_the_numbers_of_the_chunks(world: World) -> None:  # noqa: F811
    world.ready()
    world.write(versioned(world.doc("a", 1, chunks=2), 41, 2))
    world.tick()
    world.write(world.acl("a", 2, "Editor"))
    world.tick()
    assert numbers(world) == {"a": {(41, 2, 2)}}
    # And the chunks answer the new ACL (the update was not refused).
    assert [hit.uid for hit in world.hits("Editor")] == ["a", "a"]
    assert world.hits("Anonymous") == []
