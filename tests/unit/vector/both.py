"""The vector world on the fake backend and on LanceDB.

A test module that imports ``world`` from here runs each test twice.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend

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
