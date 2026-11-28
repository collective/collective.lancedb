"""The key column added in place to a real chunks table with the
approximate index: the indexes stay, and searches answer the same."""

from __future__ import annotations

from pathlib import Path

import lancedb
import pytest

from collective.lancedb.backend import vector_index
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.schema import CHUNK_KEY_FIELD

from .test_vector_index_real import CHUNKS
from .test_vector_index_real import DIM
from .test_vector_index_real import EVERYTHING
from .test_vector_index_real import Table

pytestmark = pytest.mark.lancedb


def test_the_column_is_added_beside_the_approximate_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vector_index, "MIN_ROWS", 1_000)
    table = Table(tmp_path / "db", 1_500)
    raw = lancedb.connect(str(tmp_path / "db")).open_table(CHUNKS)
    # The table as the version before the key made it.
    raw.drop_columns([CHUNK_KEY_FIELD.name, "created", "modified"])
    backend = table.backend
    backend.refresh(CHUNKS)
    assert backend.chunk_table_shape(CHUNKS, DIM) == "older"
    assert backend.build_vector_index(CHUNKS) == "created"
    raw.checkout_latest()
    indexes = sorted(index.name for index in raw.list_indices())
    assert "vector_idx" in indexes
    query = table.query()
    before = backend.search_vector(CHUNKS, EVERYTHING, query, limit=20).hits
    assert backend.add_chunk_columns(CHUNKS, DIM) == "current"
    raw.checkout_latest()
    assert sorted(index.name for index in raw.list_indices()) == indexes
    assert raw.count_rows(f"{CHUNK_KEY_FIELD.name} IS NULL") == raw.count_rows()
    again = EmbeddedBackend(tmp_path / "db")
    for found in (backend, again):
        route = vector_index.vector_route(found._handle(CHUNKS), CHUNKS)
        assert route == vector_index.Route.INDEX
        hits = found.search_vector(CHUNKS, EVERYTHING, query, limit=20).hits
        assert [(h.uid, h.chunk_index) for h in hits] == [
            (h.uid, h.chunk_index) for h in before
        ]
    again.close()
    table.backend.close()
