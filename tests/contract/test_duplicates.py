from __future__ import annotations

from typing import Any

from collective.lancedb.backend.records import Outcome


def test_find_duplicate_uids_reports_only_duplicated(harness: Any) -> None:
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u3"))
    harness.add_raw_duplicate(harness.record("u3", 2))
    harness.add_raw_duplicate(harness.record("u1", 2))
    report = harness.backend.find_duplicate_uids(harness.table, limit=10)
    assert report.uids == ("u1", "u3")
    assert not report.truncated
    assert report.scanned_rows == 5
    limited = harness.backend.find_duplicate_uids(harness.table, limit=1)
    assert limited.uids == ("u1",)
    assert limited.truncated
    states = harness.backend.row_states(harness.table, ["u1"])
    assert states["u1"].copies == 2
    assert states["u1"].generation == harness.gen(2)


def test_apply_repairs_a_duplicated_uid(harness: Any) -> None:
    harness.write(harness.record("u1", 5, title="Old"))
    harness.add_raw_duplicate(harness.record("u1", 6, title="Copy"))
    result = harness.write(harness.record("u1", 7, title="Repaired"))
    assert result.repaired_duplicates == ("u1",)
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    states = harness.backend.row_states(harness.table, ["u1"])
    assert states["u1"].copies == 1
    texts = harness.backend.fetch_texts(harness.table, harness.site_id, ["u1"])
    assert texts["u1"].title == "Repaired"
    assert harness.backend.find_duplicate_uids(harness.table, limit=10).uids == ()


def test_filter_update_on_duplicated_uid_keeps_newest_text(harness: Any) -> None:
    harness.write(harness.record("u1", 5, title="Older", acl=("a",)))
    harness.add_raw_duplicate(harness.record("u1", 7, title="Newest", acl=("a",)))
    result = harness.write(harness.filters("u1", 8, acl=("b",)))
    assert result.repaired_duplicates == ("u1",)
    assert result.outcomes == {"u1": Outcome.WRITTEN}
    states = harness.backend.row_states(harness.table, ["u1"])
    assert states["u1"].copies == 1
    assert states["u1"].generation == harness.gen(8)
    texts = harness.backend.fetch_texts(harness.table, harness.site_id, ["u1"])
    assert texts["u1"].title == "Newest"


def test_delete_rows_removes_all_copies(harness: Any) -> None:
    harness.write(harness.record("u1"), harness.tombstone("u2"), harness.record("u3"))
    harness.add_raw_duplicate(harness.record("u1", 2))
    removed = harness.backend.delete_rows(harness.table, ["u1", "u2"])
    assert removed == 3
    assert set(harness.backend.row_states(harness.table, ["u1", "u2", "u3"])) == {"u3"}
    assert harness.backend.delete_rows(harness.table, ["nope"]) == 0


def test_stale_work_on_duplicated_uid_keeps_newest_row_and_is_skipped(
    harness: Any,
) -> None:
    harness.write(harness.record("u1", 5, title="Older"))
    harness.add_raw_duplicate(harness.record("u1", 7, title="Newest"))
    result = harness.write(harness.record("u1", 6, title="Stale"))
    assert result.repaired_duplicates == ("u1",)
    assert result.outcomes == {"u1": Outcome.SKIPPED_STALE}
    states = harness.backend.row_states(harness.table, ["u1"])
    assert (states["u1"].copies, states["u1"].generation) == (1, harness.gen(7))
    texts = harness.backend.fetch_texts(harness.table, harness.site_id, ["u1"])
    assert texts["u1"].title == "Newest"


def test_search_returns_a_duplicated_uid_once(harness: Any) -> None:
    from collective.lancedb.backend.predicate import ANY_TIME
    from collective.lancedb.backend.predicate import UNRESTRICTED
    from collective.lancedb.backend.predicate import Predicate

    harness.write(harness.record("u1"), harness.record("u2"))
    harness.add_raw_duplicate(harness.record("u1", 2))
    predicate = Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)
    page = harness.backend.list_uids(harness.table, predicate, limit=10)
    assert page.uids == ("u1", "u2")
