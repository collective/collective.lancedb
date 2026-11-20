"""W-5: a writer that still holds the documents table of before a switch.

Its tick reads that table's row of an older body and writes chunks of
it, with that row's body version (spec 11, 4.7). Those chunks are no
vector candidates, since the current body is another; the comparison of
the new writer embeds the current body again, and the document is found
by its new chunks. Real LanceDB, two connections, the real tick on both
sides.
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
from tests.versions import versioned

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.search import collect_vector

pytestmark = pytest.mark.lancedb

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
