from __future__ import annotations

from typing import Any

import pytest
from tests.versions import ANY_ROW

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.schema import INDEX_PLAN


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


def _by_uid(harness: Any, *uids: str, acl: Any = None) -> Predicate:
    return Predicate(
        site_id=harness.site_id,
        acl=acl if acl is not None else UNRESTRICTED,
        dates=ANY_TIME,
        uids=uids,
    )


def test_fetch_texts_applies_the_predicate(harness: Any) -> None:
    harness.write(
        harness.record("u1", title="T1", body="B1", acl=("a",)),
        harness.record("u2", acl=("b",)),
        harness.tombstone("u3"),
    )
    harness.write(harness.record("u4", site_id="/sites/Other"))
    everything = ("u1", "u2", "u3", "u4", "nope")
    texts = harness.backend.fetch_texts(
        harness.table, _by_uid(harness, *everything), current=ANY_ROW
    )
    assert set(texts) == {"u1", "u2"}
    assert (texts["u1"].title, texts["u1"].body) == ("T1", "B1")
    assert texts["u1"].generation == harness.gen(1)
    only_a = _by_uid(harness, *everything, acl=Tokens(("a",)))
    assert set(harness.backend.fetch_texts(harness.table, only_a, current=ANY_ROW)) == {
        "u1"
    }
    assert (
        harness.backend.fetch_texts(harness.table, _by_uid(harness), current=ANY_ROW)
        == {}
    )


def test_fetch_texts_requires_uids(harness: Any) -> None:
    unbounded = Predicate(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)
    with pytest.raises(ValueError):
        harness.backend.fetch_texts(harness.table, unbounded, current=ANY_ROW)


def test_fetch_texts_keeps_null_description(harness: Any) -> None:
    harness.write(harness.record("u1", description=None))
    assert harness.texts("u1")["u1"].description is None


def test_fetch_texts_body_limit(harness: Any) -> None:
    harness.write(harness.record("u1", body="abcdef", title="Full title"))
    texts = harness.backend.fetch_texts(
        harness.table, _by_uid(harness, "u1"), current=ANY_ROW, body_limit=3
    )
    assert (texts["u1"].body, texts["u1"].title) == ("abc", "Full title")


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


def test_index_segments_has_every_index_of_a_new_table(harness: Any) -> None:
    segments = harness.backend.index_segments(harness.table)
    # The names shown on the status page: LanceDB's, which the fake copies.
    assert set(segments) == {f"{spec.column}_idx" for spec in INDEX_PLAN}
    # Each index was made once: one segment each.
    assert all(count == 1 for count in segments.values()), segments


#: Never merges: the segments of each round stay.
NO_MERGE = MaintenancePolicy(retention_seconds=900, merge_segments_above=1000)


def test_index_segments_grow_with_indexing_rounds(harness: Any) -> None:
    for number in range(4):
        harness.write(harness.record(f"u{number}"))
        harness.backend.maintain(harness.table, NO_MERGE)
    segments = harness.backend.index_segments(harness.table)
    assert len(segments) == len(INDEX_PLAN)
    assert all(count > 1 for count in segments.values()), segments


def test_maintain_merges_an_index_with_more_segments_than_the_policy(
    harness: Any,
) -> None:
    # One maintenance merges up to merge_segments of an index into one.
    policy = MaintenancePolicy(
        retention_seconds=900, merge_segments_above=2, merge_segments=100
    )
    for number in range(4):
        harness.write(harness.record(f"u{number}"))
        harness.backend.maintain(harness.table, NO_MERGE)
    assert max(harness.backend.index_segments(harness.table).values()) > 2
    harness.write(harness.record("u-last"))
    harness.backend.maintain(harness.table, policy)
    segments = harness.backend.index_segments(harness.table)
    assert all(count <= 2 for count in segments.values()), segments


def test_refresh_returns_the_current_version(harness: Any) -> None:
    harness.write(harness.record("u1"))
    assert harness.backend.refresh(harness.table) == harness.backend.version(
        harness.table
    )


class _Answers:
    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.answers.pop(0) if self.answers else True


def test_maintain_interrupted_before_the_first_step(harness: Any) -> None:
    harness.write(*(harness.record(f"u{n}") for n in range(10)))
    version = harness.backend.version(harness.table)
    report = harness.backend.maintain(
        harness.table,
        MaintenancePolicy(retention_seconds=900),
        should_continue=_Answers(False),
    )
    assert report.interrupted
    assert [step.skipped for step in report.steps] == [True] * 4
    assert all(not step.ran and step.error is None for step in report.steps)
    assert harness.backend.version(harness.table) == version
    assert harness.backend.unindexed_rows(harness.table) > 0


def test_maintain_stops_after_a_finished_step(harness: Any) -> None:
    harness.write(*(harness.record(f"u{n}") for n in range(10)))
    answers = _Answers(True, False)
    report = harness.backend.maintain(
        harness.table, MaintenancePolicy(retention_seconds=900), should_continue=answers
    )
    assert report.interrupted
    index, *rest = report.steps
    assert (index.name, index.ran, index.skipped) == ("index", True, False)
    assert [step.skipped for step in rest] == [True, True, True]
    assert harness.backend.unindexed_rows(harness.table) == 0
    assert report.version_after == harness.backend.refresh(harness.table)


def test_maintain_without_callback_is_not_interrupted(harness: Any) -> None:
    harness.write(harness.record("u1"))
    report = harness.backend.maintain(
        harness.table, MaintenancePolicy(retention_seconds=900)
    )
    assert not report.interrupted
    assert not any(step.skipped for step in report.steps)


def test_fragment_count_grows_by_one_per_write_and_drops_after_maintain(
    harness: Any,
) -> None:
    # One row at a time leaves one fragment per write;
    # maintenance compacts them.
    backend, table = harness.backend, harness.table
    harness.write(harness.record("u0"))
    start = backend.fragment_count(table)
    for number in range(1, 26):
        harness.write(harness.record(f"u{number}"))
    assert backend.fragment_count(table) == start + 25
    backend.maintain(table, MaintenancePolicy(retention_seconds=900))
    assert backend.fragment_count(table) == 1


def test_fragment_count_of_a_missing_table(harness: Any) -> None:
    from collective.lancedb.backend.errors import TableMissing
    from collective.lancedb.backend.interfaces import TableName

    with pytest.raises(TableMissing):
        harness.backend.fragment_count(TableName("documents__nowhere"))


def test_a_delete_of_nothing_adds_no_fragment(harness: Any) -> None:
    # The table's version moves, but no fragment (nor deletion file) is
    # left: the maintenance schedule counts writes of at least one row
    # only (measured on lancedb 0.41).
    backend, table = harness.backend, harness.table
    harness.write(harness.record("u1"))
    before = backend.fragment_count(table)
    assert backend.delete_rows(table, ["nobody"]) == 0
    assert backend.fragment_count(table) == before
