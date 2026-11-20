"""R-3: the nearest chunk of a document is of an older body (spec 11).

The older chunk is not used: the document is ranked by its chunk of the
current body, and it is still found by it. Chunks of one document with
two body versions are what a stopped repair or an old writer can leave.
Real LanceDB.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from collective.lancedb.backend.chunks import chunk_row
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.search import collect_vector

pytestmark = pytest.mark.lancedb

SITE = "/site"
CHUNKS = chunks_table_name(SITE)
PUBLIC = FilterColumns(("Anonymous",), None, None)
OLDER, CURRENT = 1, 2


class Catalog:
    def allow_inactive(self, query: Any) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [SimpleNamespace(UID=uid) for uid in query["UID"]]


def row(uid: str, index: int, version: int, vector: list[float]) -> dict[str, Any]:
    return chunk_row(
        SITE,
        ChunkRow(
            uid,
            "0" * 15 + "1",
            index,
            0,
            1,
            vector,
            PUBLIC,
            body_version=version,
            body_contract=BODY_CONTRACT,
            chunk_total=2 if uid == "a" else 1,
        ),
    )


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[EmbeddedBackend]:
    found = EmbeddedBackend(tmp_path / "db")
    found.ensure_chunks_table(CHUNKS, 2)
    table = lancedb.connect(str(tmp_path / "db")).open_table(CHUNKS)
    rows = [
        # "a": the nearest chunk of all is of the older body.
        row("a", 0, OLDER, [1.0, 0.0]),
        row("b", 0, CURRENT, [0.9, 0.1]),
        row("a", 1, CURRENT, [0.5, 0.5]),
    ]
    table.add(pa.Table.from_pylist(rows, schema=table.schema))
    found.refresh(CHUNKS)
    yield found
    found.close()


def test_a_stale_nearest_chunk_is_not_used(backend: EmbeddedBackend) -> None:
    found = collect_vector(
        backend,
        FinalAuthorizer(Catalog()),
        CHUNKS,
        Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
        query=[1.0, 0.0],
        filters={},
        wanted=5,
        current=CurrentVersions(
            versions={"a": CURRENT, "b": CURRENT}, contract=BODY_CONTRACT
        ),
    )
    # "a" is found by its chunk of the current body, which is farther
    # than "b"'s: the older chunk did not rank it.
    assert [hit.uid for hit in found.hits] == ["b", "a"]
