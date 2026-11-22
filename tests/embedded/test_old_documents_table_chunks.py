"""A writer holding the documents table of before a switch.

A writer that lost its turn across a table switch still names the table
of before. Chunks are written only as the set of the generation their
document row has (``plan_chunk_sets``), checked against the documents
table the writer names: its check passes against that table's older row,
and its chunks of the older generation replace the newer ones. Those
chunks carry the older body's version and are no vector candidates, and
the comparison of the chunks with the documents (asked at the end of
every reconciliation pass) puts the current ones back: no edit, no build
and no person is needed. The same write checked against the current
documents table is refused.

Two steps, real LanceDB and two connections in both: the backend's write
called directly, then the real tick on both sides (the old writer's tick
reads the older row and writes its chunks; the new writer's comparison
embeds the current body again, and the document is found by its new
chunks).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.vector.both import RealBackend
from tests.unit.vector.conftest import DIMENSION
from tests.unit.vector.conftest import SITE
from tests.unit.vector.conftest import World
from tests.unit.vector.conftest import gen
from tests.versions import versioned

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.search import collect_vector

pytestmark = pytest.mark.lancedb

PUBLIC = FilterColumns(("Anonymous",), None, None)


# -- the backend's write, called directly ------------------------------------


class Switched:
    def __init__(self, tmp_path: Path) -> None:
        self.world = World()
        self.world.backend = EmbeddedBackend(tmp_path / "db")
        self.old = EmbeddedBackend(tmp_path / "db")
        world = self.world
        # The document at generation 1, embedded, in the table of before.
        self.before = world.documents
        world.backend.ensure_table(self.before)
        world.write(world.doc("a", 1, chunks=1), tell=False)
        world.run()
        # A switch to a new documents table, then an edit (generation 3) by
        # the new writer, embedded.
        self.active = documents_table_name(SITE, seq=2)
        world.backend.ensure_table(self.active)
        world.documents = self.active
        world.write(world.doc("a", 1, chunks=1), tell=False)
        world.write(world.doc("a", 3, chunks=3))
        world.run()
        assert self.chunks() == ({"a": gen(3)}, 3)

    def chunks(self) -> tuple[dict[str, str], int]:
        backend = self.world.backend
        backend.refresh(self.world.chunks)
        return (
            backend.chunk_generations(self.world.chunks, ["a"]),
            backend.count_chunks(self.world.chunks),
        )

    def old_write(self, documents: str) -> object:
        """The old writer's set of generation 1, checked against ``documents``."""
        rows = (
            ChunkRow(
                "a",
                gen(1),
                0,
                0,
                1,
                [1.0] * DIMENSION,
                PUBLIC,
                body_version=1,
                body_contract=BODY_CONTRACT,
                chunk_total=1,
            ),
        )
        return self.old.replace_chunk_sets(
            self.world.chunks, documents, [ChunkSet("a", gen(1), rows)]
        )

    def close(self) -> None:
        self.old.close()
        self.world.backend.close()


@pytest.fixture
def switched(tmp_path: Path) -> Iterator[Switched]:
    found = Switched(tmp_path)
    yield found
    found.close()


def test_old_chunks_put_back_are_replaced_by_the_comparison_alone(
    switched: Switched,
) -> None:
    result = switched.old_write(switched.before)
    assert result.skipped_stale == ()  # type: ignore[attr-defined]
    assert switched.chunks() == ({"a": gen(1)}, 1)
    # Without a comparison the new writer's ticks find nothing to do.
    switched.world.run()
    assert switched.chunks() == ({"a": gen(1)}, 1)
    # The comparison the end of a reconciliation pass asks for (the
    # request itself is tested with the pass) is all it takes.
    switched.world.state.missed = True
    switched.world.run()
    assert switched.chunks() == ({"a": gen(3)}, 3)
    assert (switched.world.state.state, switched.world.state.scanning) == (
        "ready",
        False,
    )


def test_the_old_chunks_are_no_vector_candidates(switched: Switched) -> None:
    from collective.lancedb.backend.predicate import ANY_TIME
    from collective.lancedb.backend.predicate import UNRESTRICTED
    from collective.lancedb.backend.predicate import Predicate
    from collective.lancedb.security.current import CurrentVersions
    from collective.lancedb.vector.search import collect_vector

    switched.old_write(switched.before)
    backend = switched.world.backend
    backend.refresh(switched.world.chunks)
    # The current body is the one of generation 3.
    current = CurrentVersions(versions={"a": 3}, contract=BODY_CONTRACT)

    class Catalog:
        def allow_inactive(self, query: Any) -> bool:
            return True

        def searchResults(self, **query: Any) -> list[Any]:
            from types import SimpleNamespace

            return [SimpleNamespace(UID=uid) for uid in query["UID"]]

    from collective.lancedb.security.authorizer import FinalAuthorizer

    found = collect_vector(
        backend,
        FinalAuthorizer(Catalog()),
        switched.world.chunks,
        Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
        query=[1.0] * DIMENSION,
        filters={},
        wanted=5,
        current=current,
    )
    assert [hit.uid for hit in found.hits] == []


def test_the_same_write_against_the_current_table_is_refused(
    switched: Switched,
) -> None:
    result = switched.old_write(switched.active)
    assert result.skipped_stale == ("a",)  # type: ignore[attr-defined]
    assert switched.chunks() == ({"a": gen(3)}, 3)


# -- the real tick on both sides --------------------------------------------


OLDER, CURRENT = 1, 3


class Catalog:
    """Every uid asked for is allowed."""

    def allow_inactive(self, query: Any) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [SimpleNamespace(UID=uid) for uid in query["UID"]]


class Writers:
    def __init__(self, tmp_path: Path) -> None:
        # The new writer: the document embedded from the current table.
        self.new = World()
        self.new.backend = RealBackend(tmp_path / "db")  # type: ignore[assignment]
        self.before = self.new.documents
        self.new.backend.ensure_table(self.before)
        self.new.write(
            versioned(self.new.doc("a", 1, body="the older body"), OLDER), tell=False
        )
        self.active = documents_table_name(SITE, seq=2)
        self.new.backend.ensure_table(self.active)
        self.new.documents = self.active
        self.new.write(
            versioned(self.new.doc("a", 3, body="the current body"), CURRENT),
            tell=False,
        )
        self.new.run()
        # The old writer: another connection, still on the table of before,
        # with the document pending (it lost its turn before embedding it).
        self.old = World()
        self.old.backend = RealBackend(tmp_path / "db")  # type: ignore[assignment]
        self.old.documents = self.before
        self.old.state.start_building(self.old.contract, epoch=self.old.epoch)
        self.old.state.finish_building()
        self.old.state.add_pending("a")

    def versions(self) -> set[Any]:
        """The body versions of the chunks, as a reader sees them now."""
        self.new.backend.refresh(self.new.chunks)
        return {hit.body_version for hit in self.new.hits()}

    def found(self) -> list[str]:
        backend = self.new.backend
        backend.refresh(self.new.chunks)
        hits = collect_vector(
            backend,
            FinalAuthorizer(Catalog()),
            self.new.chunks,
            Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
            query=[1.0] + [0.0] * (DIMENSION - 1),
            filters={},
            wanted=5,
            current=CurrentVersions(versions={"a": CURRENT}, contract=BODY_CONTRACT),
        ).hits
        return [hit.uid for hit in hits]

    def close(self) -> None:
        self.old.backend.close()  # type: ignore[attr-defined]
        self.new.backend.close()  # type: ignore[attr-defined]


@pytest.fixture
def writers(tmp_path: Path) -> Iterator[Writers]:
    found = Writers(tmp_path)
    yield found
    found.close()


def test_old_chunks_are_no_candidates_until_the_comparison_writes_new_ones(
    writers: Writers,
) -> None:
    assert writers.versions() == {CURRENT}
    assert writers.found() == ["a"]
    # The old writer puts chunks of the older body back.
    writers.old.tick()
    assert writers.old.embedded_texts() == ["the older body"]
    # They are no candidates.
    assert writers.found() == []
    assert writers.versions() == {OLDER}
    # The new writer's comparison embeds the current body again; the
    # document is found by its new chunks.
    writers.new.state.missed = True
    writers.new.run()
    assert writers.new.embedded_texts()[-1] == "the current body"
    assert writers.versions() == {CURRENT}
    assert writers.found() == ["a"]
