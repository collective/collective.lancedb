from __future__ import annotations

from typing import Any

from collective.lancedb.backend.records import MaintenancePolicy


def test_row_states_omits_missing_uids(harness: Any) -> None:
    harness.write(harness.record("u1", 3), harness.tombstone("u2", 4))
    states = harness.backend.row_states(harness.table, ["u1", "u2", "nope"])
    assert set(states) == {"u1", "u2"}
    assert states["u1"].generation == harness.gen(3)
    assert not states["u1"].is_deleted
    assert states["u1"].copies == 1
    assert states["u1"].indexed_at == harness.now
    assert states["u2"].is_deleted
    assert harness.backend.row_states(harness.table, []) == {}


def test_fetch_texts_skips_tombstones_and_other_sites(harness: Any) -> None:
    harness.write(
        harness.record("u1", title="T1", description=None, body="B1"),
        harness.tombstone("u2"),
    )
    harness.write(harness.record("u3", site_id="/sites/Other"))
    texts = harness.backend.fetch_texts(
        harness.table, harness.site_id, ["u1", "u2", "u3", "nope"]
    )
    assert set(texts) == {"u1"}
    assert (texts["u1"].title, texts["u1"].description, texts["u1"].body) == (
        "T1",
        None,
        "B1",
    )
    assert texts["u1"].generation == harness.gen(1)


def test_count_rows_includes_tombstones(harness: Any) -> None:
    harness.write(harness.record("u1"), harness.tombstone("u2"))
    assert harness.backend.count_rows(harness.table) == 2


def test_unindexed_rows_is_zero_after_maintain(harness: Any) -> None:
    harness.write(*(harness.record(f"u{n}") for n in range(10)))
    assert harness.backend.unindexed_rows(harness.table) > 0
    report = harness.backend.maintain(
        harness.table, MaintenancePolicy(retention_seconds=900)
    )
    assert report.unindexed_after == 0
    assert harness.backend.unindexed_rows(harness.table) == 0
    assert report.version_after == harness.backend.version(harness.table)


def test_refresh_returns_the_current_version(harness: Any) -> None:
    harness.write(harness.record("u1"))
    assert harness.backend.refresh(harness.table) == harness.backend.version(
        harness.table
    )
