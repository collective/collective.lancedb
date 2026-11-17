from __future__ import annotations

from datetime import UTC
from datetime import datetime

import pytest

from collective.lancedb.backend.records import RETENTION_MIN_SECONDS
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.records import validate_batch

NOW = datetime(2026, 4, 11, tzinfo=UTC)
GEN = "0000000000000001"


def test_filter_columns_reject_naive_dates() -> None:
    with pytest.raises(ValueError):
        FilterColumns(("a",), datetime(2026, 1, 1), None)
    with pytest.raises(TypeError):
        FilterColumns(["a"], None, None)  # type: ignore[arg-type]


def test_batch_needs_indexed_at() -> None:
    with pytest.raises(TypeError):
        WriteBatch()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "batch",
    [
        WriteBatch(indexed_at=datetime(2026, 1, 1)),
        WriteBatch(deletes=(Tombstone("", "u", GEN),), indexed_at=NOW),
        WriteBatch(deletes=(Tombstone("/s", "u", "1"),), indexed_at=NOW),
        WriteBatch(
            deletes=(Tombstone("/s", "u", GEN), Tombstone("/s", "u", GEN)),
            indexed_at=NOW,
        ),
        WriteBatch(
            deletes=(Tombstone("/s", "u1", GEN), Tombstone("/t", "u2", GEN)),
            indexed_at=NOW,
        ),
    ],
    ids=["naive", "empty-site", "bad-generation", "repeated-uid", "two-sites"],
)
def test_invalid_batches_are_rejected(batch: WriteBatch) -> None:
    with pytest.raises(ValueError):
        validate_batch(batch)


def test_retention_has_a_lower_bound() -> None:
    with pytest.raises(ValueError):
        MaintenancePolicy(retention_seconds=RETENTION_MIN_SECONDS - 1)
    with pytest.raises(ValueError):
        MaintenancePolicy(retention_seconds=0)
    MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
    MaintenancePolicy(retention_seconds=RETENTION_MIN_SECONDS)
