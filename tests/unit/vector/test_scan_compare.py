"""What the comparison of the chunks with the documents takes as up to
date, and how much one tick reads (spec 11, 4.9.2, M4-5, M4-8).

Chunks are up to date when they are of the row's generation, carry the
row's body version and contract number, hold each index from 0 to
``chunk_total - 1`` once, and agree on those values. A row without
chunks is cut again: no chunk means an empty body, and nothing is
written; any chunk means it waits to be embedded. Run on the fake
backend and on LanceDB.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from collective.lancedb.backend.chunks import chunk_row
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.rows import document_row
from collective.lancedb.vector import vectorize

from .both import change_chunk
from .both import raw_rows
from .both import world  # noqa: F401
from .conftest import DIMENSION
from .conftest import NOW
from .conftest import SITE
from .conftest import World
from .conftest import gen


def versioned(record: DocumentRecord, version: int) -> DocumentRecord:
    return dataclasses.replace(record, body_version=version, body_contract=1)


def compare(world: World) -> list[Any]:  # noqa: F811
    world.state.missed = True
    calls = len(world.model.calls)
    world.run()
    return world.model.calls[calls:]


def numbers(world: World, uid: str) -> set[tuple[Any, ...]]:  # noqa: F811
    return {
        (hit.chunk_index, hit.body_version, hit.body_contract)
        for hit in world.hits()
        if hit.uid == uid
    }


def test_up_to_date_chunks_are_left_alone(world: World) -> None:  # noqa: F811
    world.ready()
    world.write(versioned(world.doc("a", chunks=2), 5), versioned(world.doc("b"), 6))
    world.run()
    assert compare(world) == []
    assert (world.state.state, world.state.scanning) == ("ready", False)


def test_chunks_of_another_body_version_are_embedded_again(
    world: World,  # noqa: F811
) -> None:
    world.ready()
    world.write(versioned(world.doc("a", chunks=2), 5))
    world.run()
    # The row holds another body version at the same generation.
    world.write(versioned(world.doc("a", chunks=2), 6), tell=False)
    assert compare(world) != []
    assert numbers(world, "a") == {(0, 6, 1), (1, 6, 1)}


def write_set(world: World, uid: str, indexes: list[int], total: int) -> None:  # noqa: F811
    record = versioned(world.doc(uid, chunks=total), 5)
    world.write(record, tell=False)
    world.backend.ensure_chunks_table(world.chunks, DIMENSION)
    world.backend.replace_chunk_sets(
        world.chunks,
        world.documents,
        [
            ChunkSet(
                uid,
                record.generation,
                tuple(
                    ChunkRow(
                        uid,
                        record.generation,
                        index,
                        0,
                        1,
                        [1.0] + [0.0] * (DIMENSION - 1),
                        record.filters,
                        body_version=5,
                        body_contract=1,
                        chunk_total=total,
                    )
                    for index in indexes
                ),
            )
        ],
    )


@pytest.mark.parametrize(
    ("indexes", "total"),
    [([0, 2], 3), ([0, 1], 3), ([1, 2], 2), ([0, 1, 2], 2)],
    ids=["gap", "short", "shifted", "beyond"],
)
def test_a_set_without_each_index_once_is_embedded_again(
    world: World,  # noqa: F811
    indexes: list[int],
    total: int,
) -> None:
    world.ready()
    write_set(world, "a", indexes, total)
    assert compare(world) != []
    assert numbers(world, "a") == {(i, 5, 1) for i in range(total)}


def test_a_whole_set_is_left_alone(world: World) -> None:  # noqa: F811
    world.ready()
    write_set(world, "a", [0, 1, 2], 3)
    assert compare(world) == []


@pytest.mark.parametrize(
    "values",
    [{"chunk_total": 4}, {"body_version": 9}, {"body_contract": 2}],
    ids=["total", "version", "contract"],
)
def test_a_set_that_disagrees_is_embedded_again(
    world: World,  # noqa: F811
    values: dict[str, int],
) -> None:
    world.ready()
    write_set(world, "a", [0, 1, 2], 3)
    change_chunk(world, "a", 1, **values)
    assert compare(world) != []
    assert numbers(world, "a") == {(i, 5, 1) for i in range(3)}


def test_an_empty_body_is_cut_and_not_embedded(world: World) -> None:  # noqa: F811
    # M4-5: no chunks and an empty body: done, without a write.
    world.ready()
    world.write(versioned(world.doc("a", body=""), 5), tell=False)
    world.backend.replaces.clear()
    assert compare(world) == []
    assert world.backend.replaces == []
    assert compare(world) == []
    assert world.backend.replaces == []
    # A body is added: it is embedded.
    world.write(versioned(world.doc("a", 2, body="now some words"), 6))
    world.run()
    assert world.chunk_counts() == {"a": 1}


def test_a_body_without_chunks_is_embedded(world: World) -> None:  # noqa: F811
    world.ready()
    world.write(versioned(world.doc("a", chunks=2), 5), tell=False)
    assert compare(world) != []
    assert world.chunk_counts() == {"a": 2}


def test_each_read_stops_at_its_limit_and_the_scan_reaches_the_end(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # M4-8: a uid with many rows in both tables, uids that are not hex.
    monkeypatch.setattr(vectorize, "CURSOR_SCAN", 4)
    monkeypatch.setattr(vectorize, "CHUNK_KEY_ROWS", 4)
    uids = ["a b", "dup", "zz-last", "\u00e4-umlaut"]
    world.ready()
    for uid in uids:
        world.write(versioned(world.doc(uid, chunks=2), 5))
    world.run()
    older = versioned(world.doc("dup", chunks=2), 5)
    raw_rows(
        world,
        world.documents,
        [document_row(older, NOW) for _ in range(9)],
    )
    filters = FilterColumns(("Anonymous",), None, None)
    raw_rows(
        world,
        world.chunks,
        [
            chunk_row(
                SITE,
                ChunkRow(
                    "zz-last",
                    gen(1),
                    0,
                    0,
                    1,
                    [1.0] + [0.0] * (DIMENSION - 1),
                    filters,
                    body_version=5,
                    body_contract=1,
                    chunk_total=2,
                ),
            )
            for _ in range(9)
        ],
    )
    pages: list[tuple[str, int, int, bool]] = []
    backend: Any = world.backend

    def counted(name: str) -> Any:
        real = getattr(backend, name)

        def read(*args: Any, limit: int, **kw: Any) -> Any:
            page = real(*args, limit=limit, **kw)
            pages.append((name, len(page.rows), limit, page.cut))
            return page

        return read

    for name in ("scan_document_keys", "chunk_keys"):
        monkeypatch.setattr(backend, name, counted(name))
    world.state.missed = True
    world.run()
    assert pages
    # Within the limits set above, as the backend was asked and stopped.
    assert all(rows <= 4 and limit == 4 for _, rows, limit, _ in pages)
    # Both reads were stopped by their limit at least once.
    assert {name for name, _, _, cut in pages if cut} == {
        "scan_document_keys",
        "chunk_keys",
    }
    # The last uid was reached and every document has its chunks.
    assert (world.state.state, world.state.scanning) == ("ready", False)
    assert set(world.chunk_counts()) == set(uids)
