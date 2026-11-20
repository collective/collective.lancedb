"""The full-text side of hybrid search checks each row (spec 11 R-5).

Hybrid search asks the documents table by itself, apart from the keyword
index. A word only an older row of a document has must not bring the
document in, and a word of its current row must. No chunk of that
document is a vector candidate here, so the vector side can neither hide
nor stand in for the full-text side. Real LanceDB.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.syntax import parse_catalog_text
from collective.lancedb.vector.service import rank_candidates

pytestmark = pytest.mark.lancedb

SITE = "/plone"
WHEN = datetime(2026, 11, 20, tzinfo=UTC)
PUBLIC = FilterColumns(("Anonymous",), None, None)
DIM = 3
CURRENT = CurrentVersions(versions={"doc": 2, "vec": 1}, contract=1)


def record(uid: str, generation: int, version: int, body: str) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        uid,
        f"{generation:016x}",
        "Report",
        None,
        body,
        PUBLIC,
        body_version=version,
        body_contract=1,
    )


class Catalog:
    def allow_inactive(self, query: Any) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [SimpleNamespace(UID=uid) for uid in query["UID"]]


class Model:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[EmbeddedBackend]:
    found = EmbeddedBackend(tmp_path / "db")
    documents, chunks = documents_table_name(SITE), chunks_table_name(SITE)
    found.ensure_table(documents)
    found.apply(
        documents,
        WriteBatch(
            upserts=(
                record("doc", 2, 2, "beta current"),
                record("vec", 1, 1, "unrelated"),
            ),
            indexed_at=WHEN,
        ),
    )
    # The older body of "doc", left as a second row.
    raw = lancedb.connect(str(tmp_path / "db")).open_table(documents)
    raw.add(
        pa.Table.from_pylist(
            [document_row(record("doc", 1, 1, "alpha secret"), WHEN)],
            schema=table_schema(),
        )
    )
    found.refresh(documents)
    # Only "vec" has a chunk: the vector side never brings "doc".
    found.ensure_chunks_table(chunks, DIM)
    found.replace_chunk_sets(
        chunks,
        documents,
        [
            ChunkSet(
                "vec",
                f"{1:016x}",
                (
                    ChunkRow(
                        "vec",
                        f"{1:016x}",
                        0,
                        0,
                        3,
                        [1.0, 0.0, 0.0],
                        PUBLIC,
                        body_version=1,
                        body_contract=1,
                        chunk_total=1,
                    ),
                ),
            )
        ],
    )
    found.refresh(chunks)
    yield found
    found.close()


def hybrid(backend: EmbeddedBackend, text: str) -> set[str]:
    ranked = rank_candidates(
        backend,
        FinalAuthorizer(Catalog()),
        documents=documents_table_name(SITE),
        chunks=chunks_table_name(SITE),
        site_id=SITE,
        current=CURRENT,
        tokens=Tokens(("Anonymous",)),
        mode="hybrid",
        node=parse_catalog_text(text).node,
        filters={},
        provider=Model(),
    )
    return {hit.uid for hit in ranked.hits}


def test_a_word_of_an_older_row_brings_no_document(backend: EmbeddedBackend) -> None:
    assert "doc" not in hybrid(backend, "secret")


def test_a_word_of_the_current_row_brings_the_document(
    backend: EmbeddedBackend,
) -> None:
    assert "doc" in hybrid(backend, "beta")
