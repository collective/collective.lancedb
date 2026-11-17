from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import WriteBatch


def text(harness: Any, uid: str) -> Any:
    return harness.backend.fetch_texts(harness.table, harness.site_id, [uid]).get(uid)


def state(harness: Any, uid: str) -> Any:
    return harness.backend.row_states(harness.table, [uid]).get(uid)


def test_upsert_inserts_then_replaces(harness: Any) -> None:
    result = harness.write(harness.record("u1", 1, title="First"))
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    assert result.rows_written == 1
    harness.write(harness.record("u1", 2, title="Second", body="New body"))
    assert text(harness, "u1").title == "Second"
    assert text(harness, "u1").body == "New body"
    assert state(harness, "u1").generation == harness.gen(2)
    assert harness.backend.count_rows(harness.table) == 1


def test_older_generation_is_skipped(harness: Any) -> None:
    harness.write(harness.record("u1", 5, title="Newer"))
    result = harness.write(harness.record("u1", 4, title="Older"))
    assert result.outcomes == {"u1": Outcome.SKIPPED_STALE}
    assert result.rows_written == 0
    assert text(harness, "u1").title == "Newer"


def test_same_generation_is_written_again(harness: Any) -> None:
    harness.write(harness.record("u1", 5, title="First try"))
    result = harness.write(harness.record("u1", 5, title="Retry"))
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    assert text(harness, "u1").title == "Retry"


def test_delete_makes_a_tombstone_and_clears_text(harness: Any) -> None:
    harness.write(harness.record("u1", 1))
    result = harness.write(harness.tombstone("u1", 2))
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    row = state(harness, "u1")
    assert row.is_deleted
    assert row.generation == harness.gen(2)
    assert text(harness, "u1") is None
    assert harness.backend.count_rows(harness.table) == 1


def test_delete_without_row_leaves_a_tombstone(harness: Any) -> None:
    result = harness.write(harness.tombstone("u1", 3))
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    assert state(harness, "u1").is_deleted


def test_stale_upsert_after_delete_is_skipped(harness: Any) -> None:
    harness.write(harness.tombstone("u1", 3))
    result = harness.write(harness.record("u1", 2))
    assert result.outcomes == {"u1": Outcome.SKIPPED_STALE}
    assert state(harness, "u1").is_deleted


def test_upsert_over_tombstone_with_newer_generation(harness: Any) -> None:
    harness.write(harness.tombstone("u1", 3))
    harness.write(harness.record("u1", 4, title="Back"))
    assert not state(harness, "u1").is_deleted
    assert text(harness, "u1").title == "Back"


def test_filter_update_changes_only_filter_columns(harness: Any) -> None:
    harness.write(
        harness.record("u1", 1, title="T", description="D", body="B", acl=("a",))
    )
    result = harness.write(harness.filters("u1", 2, acl=("b",)))
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    after = text(harness, "u1")
    assert (after.title, after.description, after.body) == ("T", "D", "B")
    assert after.generation == harness.gen(2)


def test_filter_update_without_row_is_skipped_missing(harness: Any) -> None:
    result = harness.write(harness.filters("u1", 2))
    assert result.outcomes == {"u1": Outcome.SKIPPED_MISSING}
    assert state(harness, "u1") is None


def test_filter_update_on_tombstone_is_skipped_missing(harness: Any) -> None:
    harness.write(harness.tombstone("u1", 1))
    result = harness.write(harness.filters("u1", 2))
    assert result.outcomes == {"u1": Outcome.SKIPPED_MISSING}
    assert state(harness, "u1").is_deleted


def test_batch_with_repeated_uid_is_rejected(harness: Any) -> None:
    version = harness.backend.version(harness.table)
    with pytest.raises(ValueError):
        harness.write(harness.record("u1", 1), harness.tombstone("u1", 1))
    assert harness.backend.version(harness.table) == version


def test_one_batch_advances_version_by_one(harness: Any) -> None:
    harness.write(harness.record("u2", 1))
    version = harness.backend.version(harness.table)
    result = harness.write(
        harness.record("u1", 1), harness.tombstone("u2", 2), harness.filters("u3", 1)
    )
    assert result.version == version + 1
    assert harness.backend.version(harness.table) == version + 1
    assert result.outcomes == {
        "u1": Outcome.WRITTEN,
        "u2": Outcome.WRITTEN,
        "u3": Outcome.SKIPPED_MISSING,
    }
    assert result.rows_written == 2


def test_batch_with_nothing_to_write_keeps_version(harness: Any) -> None:
    harness.write(harness.record("u1", 5))
    version = harness.backend.version(harness.table)
    result = harness.write(harness.record("u1", 4), harness.filters("u9", 1))
    assert result.rows_written == 0
    assert result.version == version
    assert harness.backend.version(harness.table) == version
    empty = harness.backend.apply(harness.table, WriteBatch(indexed_at=harness.now))
    assert empty.version == version
    assert empty.outcomes == {}


def test_invalid_generation_is_rejected_before_any_write(harness: Any) -> None:
    # An item with a malformed generation cannot even be made, so no batch
    # carrying it reaches the table.
    version = harness.backend.version(harness.table)
    with pytest.raises(ValueError):
        type(harness.tombstone("u2"))(harness.site_id, "u2", "00000000000000AB")
    assert harness.backend.version(harness.table) == version


def test_batch_with_mixed_site_ids_is_rejected(harness: Any) -> None:
    version = harness.backend.version(harness.table)
    with pytest.raises(ValueError):
        harness.write(
            harness.record("u1"), harness.record("u2", site_id="/sites/Other")
        )
    assert harness.backend.version(harness.table) == version
    assert harness.backend.row_states(harness.table, ["u1", "u2"]) == {}
