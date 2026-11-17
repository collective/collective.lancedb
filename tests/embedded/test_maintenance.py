"""Maintenance of a real table (spec 03 5.2)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.embedded.test_embedded import TABLE
from tests.embedded.test_embedded import record
from tests.embedded.test_embedded import write

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import MaintenancePolicy

pytestmark = pytest.mark.lancedb


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[EmbeddedBackend]:
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_table(TABLE)
    yield backend
    backend.close()


def test_cleanup_keeps_versions_inside_retention(backend: EmbeddedBackend) -> None:
    for generation in range(1, 4):
        write(backend, record(f"u{generation}", generation))
    old = backend.version(TABLE)
    report = backend.maintain(TABLE, MaintenancePolicy(retention_seconds=300))
    # Every version is younger than the retention: readers still at an
    # older version keep their files.
    assert report.versions_removed == 0
    assert old < report.version_after
