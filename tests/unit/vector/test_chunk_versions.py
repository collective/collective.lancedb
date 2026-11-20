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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.schema import documents_table_name

from .conftest import SITE
from .conftest import World


class RealBackend(EmbeddedBackend):
    """LanceDB, with the counters the world reads."""

    def __init__(self, uri: Path) -> None:
        super().__init__(uri)
        self.replaces: list[list[str]] = []
        self.fail_replace: set[str] = set()
        self.body_reads: list[list[str] | None] = []

    def replace_chunk_sets(self, table: Any, documents: Any, items: Any) -> Any:
        self.replaces.append([item.uid for item in items])
        return super().replace_chunk_sets(table, documents, items)

    def read_records(self, table: Any, site_id: str, **kw: Any) -> Any:
        if kw.get("with_body", True):
            self.body_reads.append(kw.get("uids"))
        return super().read_records(table, site_id, **kw)


@pytest.fixture(params=["fake", pytest.param("lancedb", marks=pytest.mark.lancedb)])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    found = World()
    if request.param == "lancedb":
        real = RealBackend(tmp_path / "db")
        real.ensure_table(found.documents)
        found.backend = real  # type: ignore[assignment]
    yield found
    if isinstance(found.backend, EmbeddedBackend):
        found.backend.close()


def versioned(record: DocumentRecord, version: int, contract: int) -> DocumentRecord:
    return dataclasses.replace(record, body_version=version, body_contract=contract)


def numbers(world: World) -> dict[str, set[tuple[Any, Any, Any]]]:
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


def test_chunks_copy_the_numbers_of_their_document_row(world: World) -> None:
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


def test_a_row_without_numbers_gives_chunks_without_them(world: World) -> None:
    # Rows written before the columns existed: the chunks say so too, and
    # the reader decides about them (they are not given a number).
    world.ready()
    world.write(
        dataclasses.replace(
            world.doc("a", chunks=2), body_version=None, body_contract=None
        )
    )
    world.tick()
    assert numbers(world) == {"a": {(None, None, 2)}}


def test_chunks_follow_the_documents_table_they_read(world: World) -> None:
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


def test_an_acl_change_keeps_the_numbers_of_the_chunks(world: World) -> None:
    world.ready()
    world.write(versioned(world.doc("a", 1, chunks=2), 41, 2))
    world.tick()
    world.write(world.acl("a", 2, "Editor"))
    world.tick()
    assert numbers(world) == {"a": {(41, 2, 2)}}
    # And the chunks answer the new ACL (the update was not refused).
    assert [hit.uid for hit in world.hits("Editor")] == ["a", "a"]
    assert world.hits("Anonymous") == []
