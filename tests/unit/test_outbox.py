from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import transaction
from ZODB.utils import z64

from collective.lancedb.generation import tid_to_generation
from collective.lancedb.indexing import outbox as outbox_module
from collective.lancedb.indexing.outbox import RETRY_BASE
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import UncommittedJob

NOW = 1_800_000_000_000_000


@pytest.fixture
def ordered_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    counter = iter(range(1000))
    monkeypatch.setattr(outbox_module, "new_job_id", lambda: f"job{next(counter):03d}")


@pytest.fixture
def conn(file_db: Any) -> Iterator[Any]:
    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    connection.root()["outbox"] = Outbox()
    manager.commit()
    connection.manager = manager
    yield connection
    manager.abort()
    connection.close()


def box(conn: Any) -> Outbox:
    outbox: Outbox = conn.root()["outbox"]
    return outbox


def commit(conn: Any) -> str:
    conn.manager.commit()
    return tid_to_generation(conn.db().lastTransaction())


def test_add_writes_only_uid_and_kind(conn: Any) -> None:
    job_id = box(conn).add("uid-1", "upsert", now=NOW)
    record = dict(box(conn).jobs[job_id])
    assert set(record) == {
        "uid",
        "kind",
        "created_at",
        "available_at",
        "attempts",
        "generation",
        "last_error",
        "state",
        "key_priority",
    }
    assert (record["uid"], record["kind"], record["generation"]) == (
        "uid-1",
        "upsert",
        None,
    )
    assert all(isinstance(value, str | int | type(None)) for value in record.values())


def test_claim_orders_delete_and_security_before_upsert(
    conn: Any, ordered_ids: None
) -> None:
    outbox = box(conn)
    outbox.add("u-upsert", "upsert", now=NOW - 30)
    outbox.add("u-security", "security_update", now=NOW - 10)
    outbox.add("u-delete", "delete", now=NOW - 20)
    commit(conn)
    uids = [work.uid for work in box(conn).claim(10, now=NOW)]
    assert uids == ["u-delete", "u-security", "u-upsert"]
    assert [work.uid for work in box(conn).claim(2, now=NOW)] == uids[:2]


def test_claim_skips_work_not_yet_available(conn: Any) -> None:
    box(conn).add("later", "upsert", now=NOW + 5)
    commit(conn)
    assert box(conn).claim(10, now=NOW) == []
    assert [work.uid for work in box(conn).claim(10, now=NOW + 5)] == ["later"]


def test_claim_folds_all_jobs_of_a_uid(conn: Any) -> None:
    outbox = box(conn)
    first = outbox.add("u1", "security_update", now=NOW)
    commit(conn)
    second = box(conn).add("u1", "upsert", now=NOW + 1000)  # not yet available
    commit(conn)
    works = box(conn).claim(10, now=NOW)
    assert len(works) == 1
    assert works[0].kind == "upsert"
    assert set(works[0].job_ids) == {first, second}


def test_claim_does_not_modify(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    box(conn).claim(10, now=NOW)
    assert not conn._registered_objects


def test_generation_is_serial_of_committed_record(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    generation = commit(conn)
    box(conn).add("u2", "upsert", now=NOW)
    later = commit(conn)
    works = {work.uid: work for work in box(conn).claim(10, now=NOW)}
    assert works["u1"].generation == generation
    assert works["u2"].generation == later > generation


def test_uncommitted_job_is_refused(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    with pytest.raises(UncommittedJob):
        box(conn).claim(10, now=NOW)


def test_merged_generation_is_group_maximum(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    box(conn).add("u1", "security_update", now=NOW)
    last = commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    assert work.generation == last
    assert work.kind == "upsert"


def test_generation_is_pinned_on_retry(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    generation = commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    assert box(conn).retry(work, now=NOW, error="OSError", max_attempts=5)
    commit(conn)  # the record is rewritten: its serial is now newer
    (again,) = box(conn).claim(10, now=NOW + RETRY_BASE)
    assert again.generation == generation
    assert again.attempts == 1


def test_complete_only_marks_records_done(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    box(conn).add("u2", "delete", now=NOW)
    commit(conn)
    for work in box(conn).claim(10, now=NOW):
        box(conn).complete(work)
    commit(conn)
    outbox = box(conn)
    assert len(outbox.jobs) == len(outbox.pending) == len(outbox.by_uid) == 2
    assert {record["state"] for record in outbox.jobs.values()} == {"done"}
    assert outbox.pending_count() == 0
    assert outbox.claim(10, now=NOW) == []
    assert len(outbox.last_scan) == 2


def test_sweep_removes_keys_and_record_of_done_jobs(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    works = box(conn).claim(10, now=NOW)
    for work in works:
        box(conn).complete(work)
    commit(conn)
    outbox = box(conn)
    result = outbox.sweep(limit=100, keys=outbox.keys_of(works[0]))
    commit(conn)
    assert result.removed == 1
    assert len(outbox.jobs) == len(outbox.pending) == len(outbox.by_uid) == 0
    assert outbox.pending_count() == 0


def test_pending_key_time_is_created_at_and_never_changes(conn: Any) -> None:
    job_id = box(conn).add("u1", "security_update", now=NOW)
    box(conn).absorb(job_id, "upsert")
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    box(conn).retry(work, now=NOW + 5, error="OSError", max_attempts=5)
    commit(conn)
    assert list(box(conn).pending.keys()) == [(2, NOW, job_id)]


@pytest.mark.parametrize(
    ("jobs", "unsettled"),
    [
        (["upsert"], True),
        (["retry-upsert"], True),
        (["dead-upsert"], True),
        (["dead-delete"], True),
        (["security_update"], False),
        (["dead-security_update"], False),
        ([], False),
    ],
)
def test_body_unsettled_table(conn: Any, jobs: list[str], unsettled: bool) -> None:
    for job in jobs:
        kind = job.split("-")[-1]
        box(conn).add("u1", kind, now=NOW)  # type: ignore[arg-type]
        commit(conn)
        if job.startswith(("retry", "dead")):
            (work,) = box(conn).claim(10, now=NOW)
            attempts = 1 if job.startswith("dead") else 5
            box(conn).retry(work, now=NOW, error="OSError", max_attempts=attempts)
            commit(conn)
    assert (box(conn).body_unsettled(["u1"]) == {"u1"}) is unsettled


def test_security_update_after_dead_upsert_is_claimed_as_upsert(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    box(conn).retry(work, now=NOW, error="OSError", max_attempts=1)
    commit(conn)
    box(conn).add("u1", "security_update", now=NOW + 1)
    commit(conn)
    (later,) = box(conn).claim(10, now=NOW + 1)
    assert later.kind == "upsert"


def test_dead_upsert_cleared_by_successful_upsert(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    box(conn).retry(work, now=NOW, error="OSError", max_attempts=1)
    commit(conn)
    box(conn).add("u1", "upsert", now=NOW + 1)
    commit(conn)
    (again,) = box(conn).claim(10, now=NOW + 1)
    box(conn).complete(again)
    commit(conn)
    outbox = box(conn)
    assert outbox.body_unsettled(["u1"]) == frozenset()
    assert len(outbox.dead) == len(outbox.dead_by_uid) == 0
    assert outbox.jobs[work.job_ids[0]]["state"] == "done"


@pytest.mark.parametrize(
    ("unsettled", "untrusted", "takeover", "kind"),
    [
        (False, False, False, "security_update"),
        (True, False, False, "upsert"),
        (False, True, False, "upsert"),
        (False, False, True, "upsert"),
    ],
)
def test_settle_kind_table(
    unsettled: bool, untrusted: bool, takeover: bool, kind: str
) -> None:
    from collective.lancedb.indexing.outbox import settle_kind

    assert (
        settle_kind(
            "security_update",
            body_unsettled=unsettled,
            rows_untrusted=untrusted,
            after_takeover=takeover,
        )
        == kind
    )
    assert (
        settle_kind(
            "delete", body_unsettled=True, rows_untrusted=True, after_takeover=True
        )
        == "delete"
    )


def test_rows_untrusted_only_for_restart_builds(conn: Any) -> None:
    from persistent.mapping import PersistentMapping

    outbox = box(conn)
    assert not outbox.rows_untrusted()
    outbox.build = PersistentMapping({"restart": False})
    assert not outbox.rows_untrusted()
    outbox.build = PersistentMapping({"restart": True})
    assert outbox.rows_untrusted()


def test_retry_backs_off_and_dies_after_max_attempts(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    now = NOW
    for attempt in range(1, 3):
        (work,) = box(conn).claim(10, now=now)
        assert box(conn).retry(work, now=now, error="RuntimeError", max_attempts=3)
        commit(conn)
        wait = RETRY_BASE * 2 ** (attempt - 1)
        assert box(conn).claim(10, now=now + wait - 1) == []
        now += wait
    (work,) = box(conn).claim(10, now=now)
    assert not box(conn).retry(work, now=now, error="RuntimeError", max_attempts=3)
    commit(conn)
    assert box(conn).stats().dead == 1
    assert box(conn).pending_count() == 0


def test_retry_error_is_a_type_name(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    with pytest.raises(ValueError):
        box(conn).retry(work, now=NOW, error="title: secret", max_attempts=5)


def test_dead_jobs_are_not_claimed(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    box(conn).retry(work, now=NOW, error="OSError", max_attempts=1)
    commit(conn)
    assert box(conn).claim(10, now=NOW + RETRY_MAX_US) == []
    box(conn).add("u1", "upsert", now=NOW)  # a new edit flows normally
    commit(conn)
    (fresh,) = box(conn).claim(10, now=NOW)
    assert len(fresh.job_ids) == 1


RETRY_MAX_US = 10**12


def test_requeue_dead(conn: Any) -> None:
    box(conn).add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW)
    box(conn).retry(work, now=NOW, error="OSError", max_attempts=1)
    commit(conn)
    assert box(conn).requeue_dead(now=NOW, limit=10) == 1
    commit(conn)
    (back,) = box(conn).claim(10, now=NOW)
    assert (back.uid, back.attempts) == ("u1", 0)
    assert box(conn).stats().dead == 0


def test_absorb_rekeys_priority(conn: Any) -> None:
    job_id = box(conn).add("u1", "security_update", now=NOW)
    assert box(conn).absorb(job_id, "upsert")
    commit(conn)
    outbox = box(conn)
    assert outbox.jobs[job_id]["kind"] == "upsert"
    assert list(outbox.pending.keys()) == [(2, NOW, job_id)]
    assert not outbox.absorb("missing", "upsert")


def test_stats_caps_scan(conn: Any) -> None:
    for number in range(5):
        box(conn).add(f"u{number}", "upsert", now=NOW + number)
    commit(conn)
    stats = box(conn).stats(limit=3)
    assert (stats.pending, stats.capped, stats.oldest_pending_created_at) == (
        5,
        True,
        NOW,
    )
    assert not box(conn).stats().capped


def test_generation_of_ghost_record_is_read_after_loading(conn: Any) -> None:
    box(conn).request_build(now=NOW)
    generation = commit(conn)
    # Another connection holds the build record as a ghost until it is read.
    manager = transaction.TransactionManager()
    other = conn.db().open(transaction_manager=manager)
    try:
        other.cacheMinimize()
        outbox = other.root()["outbox"]
        build = outbox.build
        assert build._p_changed is None and build._p_serial == z64
        assert outbox.build_generation() == generation
    finally:
        manager.abort()
        other.close()


def test_flush_moves_at_most_flush_max(conn: Any) -> None:
    outbox = box(conn)
    outbox.request_build(now=NOW)
    commit(conn)
    uids = tuple(f"u{n:04d}" for n in range(outbox_module.FLUSH_MAX + 30))
    outbox.build["retry_uids"] = uids
    assert outbox.flush_build_retries(now=NOW) == outbox_module.FLUSH_MAX
    assert len(outbox.build["retry_uids"]) == 30
    assert outbox.pending_count() == outbox_module.FLUSH_MAX
    assert outbox.flush_build_retries(now=NOW) == 30
    assert not outbox.build_retries_pending()


def test_body_unsettled_cost_is_per_uid(conn: Any) -> None:
    outbox = box(conn)
    for number in range(1000):
        outbox.add(f"u{number:04d}", "upsert", now=NOW + number)
    outbox.add("u0500", "security_update", now=NOW + 2000)
    commit(conn)
    jobs = outbox.jobs
    read: list[str] = []

    class Counting:
        def get(self, key: str, default: Any = None) -> Any:
            read.append(key)
            return jobs.get(key, default)

    outbox.jobs = Counting()
    try:
        assert outbox.body_unsettled(["u0500", "missing"]) == frozenset({"u0500"})
    finally:
        outbox.jobs = jobs
    # Only the records of the uids asked about, not the 1,000 others.
    assert len(read) == 2


def test_requeue_dead_moves_out_of_dead_by_uid(conn: Any) -> None:
    outbox = box(conn)
    outbox.add("u1", "upsert", now=NOW)
    commit(conn)
    (work,) = outbox.claim(10, now=NOW)
    outbox.retry(work, now=NOW, error="ValueError", max_attempts=1)
    commit(conn)
    assert "u1" in outbox.dead_by_uid
    assert outbox.requeue_dead(now=NOW + 1, limit=10) == 1
    # Right away, in the same transaction: no dead record is left for u1.
    assert "u1" not in outbox.dead_by_uid
    assert len(outbox.dead) == 0
    assert outbox.body_unsettled(["u1"]) == frozenset({"u1"})  # a new job waits


# -- rows distrusted after a rollback (spec 08-F2) ----------------------------


def test_distrusted_rows_are_untrusted_and_acl_changes_become_upserts(
    conn: Any,
) -> None:
    outbox = box(conn)
    outbox.distrust_rows(now=NOW)
    assert outbox.rows_untrusted()
    outbox.add("u1", "security_update", now=NOW)
    commit(conn)
    (work,) = box(conn).claim(10, now=NOW + 1)
    # The row may hold older text: the change is written with the text.
    assert work.kind == "upsert"


def test_whole_build_started_after_the_distrust_ends_it(conn: Any) -> None:
    outbox = box(conn)
    outbox.distrust_rows(now=NOW)
    assert outbox.request_build(now=NOW + 1)
    assert outbox.rows_untrusted()
    outbox.finish_build()
    assert not outbox.rows_untrusted()


def test_failed_build_keeps_the_rows_distrusted(conn: Any) -> None:
    outbox = box(conn)
    outbox.distrust_rows(now=NOW)
    outbox.request_build(now=NOW + 1)
    outbox.fail_build("BackendWriteError")
    assert outbox.rows_untrusted()
    # Started again and ended: trusted again.
    outbox.request_build(now=NOW + 2)
    outbox.finish_build()
    assert not outbox.rows_untrusted()


def test_build_started_before_the_distrust_does_not_end_it(conn: Any) -> None:
    outbox = box(conn)
    outbox.request_build(now=NOW)
    outbox.distrust_rows(now=NOW + 1)
    outbox.finish_build()
    assert outbox.rows_untrusted()


def test_outbox_made_before_the_distrust_existed_trusts_its_rows(conn: Any) -> None:
    outbox = box(conn)
    # An outbox stored by an earlier version has no such attribute.
    outbox.__dict__.pop("rows_distrusted_at", None)
    assert not outbox.rows_untrusted()


def test_build_asked_after_the_distrust_ends_it_whatever_the_clocks(
    conn: Any,
) -> None:
    # The build is asked on a host whose clock is behind the rollback's.
    outbox = box(conn)
    outbox.distrust_rows(now=NOW + 60_000_000)
    outbox.request_build(now=NOW)
    outbox.finish_build()
    assert not outbox.rows_untrusted()


def test_build_asked_before_the_distrust_does_not_end_it_whatever_the_clocks(
    conn: Any,
) -> None:
    # The build was asked on a host whose clock is ahead of the rollback's:
    # its start time is later, but it began before the rows were distrusted.
    outbox = box(conn)
    outbox.request_build(now=NOW + 60_000_000)
    outbox.distrust_rows(now=NOW)
    outbox.finish_build()
    assert outbox.rows_untrusted()


def test_stopped_build_from_before_the_distrust_does_not_end_it(conn: Any) -> None:
    # (b) A record made before the distrust, stopped by an error, with a
    # later start time: ending it does not trust the rows.
    outbox = box(conn)
    outbox.request_build(now=NOW + 60_000_000)
    outbox.fail_build("BackendWriteError")
    outbox.distrust_rows(now=NOW)
    outbox.finish_build()
    assert outbox.rows_untrusted()


def test_build_asked_before_a_second_distrust_does_not_end_it(conn: Any) -> None:
    # (c) The rows were distrusted again after the build was asked for: it
    # saw the first mark, not the current one.
    outbox = box(conn)
    outbox.distrust_rows(now=NOW)
    outbox.request_build(now=NOW + 1)
    outbox.distrust_rows(now=NOW + 2)
    outbox.finish_build()
    assert outbox.rows_untrusted()


def test_second_distrust_at_the_same_time_is_still_told_apart(conn: Any) -> None:
    # Two rollbacks with the same time value (two hosts' clocks): the
    # build asked between them must not end the second one.
    outbox = box(conn)
    outbox.distrust_rows(now=NOW)
    outbox.request_build(now=NOW + 1)
    outbox.distrust_rows(now=NOW)
    outbox.finish_build()
    assert outbox.rows_untrusted()
