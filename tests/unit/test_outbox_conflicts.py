"""Concurrent transactions on one outbox, on FileStorage (which resolves
conflicts as in production), with the real Outbox class.

The worker's tick changes only fields of job records, never the trees edits
add keys to; the sweep removes finished keys in a short transaction of its
own and gives way when it collides. Every call is recorded as a start and an
end; rounds that were rolled back are counted apart, and a missing end
record means the run cannot be judged.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

import pytest
import transaction
from tests.versions import body_unsettled
from ZODB.POSException import ConflictError

from collective.lancedb.indexing import outbox as outbox_module
from collective.lancedb.indexing.outbox import Outbox

NOW = 1_800_000_000_000_000
SIZES = [0, 30, 100, 1000]


def open_conn(db: Any) -> Any:
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    connection.manager = manager
    return connection


def box(connection: Any) -> Outbox:
    outbox: Outbox = connection.root()["outbox"]
    return outbox


@dataclass
class Calls:
    """Start and end of every call, by kind."""

    events: list[tuple[str, int, str]] = field(default_factory=list)
    counter: int = 0

    def start(self, kind: str) -> int:
        self.counter += 1
        self.events.append((kind, self.counter, "start"))
        return self.counter

    def end(self, kind: str, number: int, outcome: str) -> None:
        self.events.append((kind, number, outcome))

    def summary(self) -> dict[str, Any]:
        starts = {(k, n) for k, n, e in self.events if e == "start"}
        ends = {(k, n): e for k, n, e in self.events if e != "start"}
        missing = starts - set(ends)
        counts: dict[str, dict[str, int]] = {}
        for (kind, _n), outcome in ends.items():
            counts.setdefault(kind, {}).setdefault(outcome, 0)
            counts[kind][outcome] += 1
        return {"judged": not missing, "missing": len(missing), "counts": counts}


def commit(connection: Any, calls: Calls, kind: str) -> bool:
    number = calls.start(kind)
    try:
        connection.manager.commit()
    except ConflictError:
        connection.manager.abort()
        calls.end(kind, number, "rolled_back")
        return False
    calls.end(kind, number, "committed")
    return True


def prefilled(db: Any, count: int) -> None:
    setup = open_conn(db)
    outbox = Outbox()
    setup.root()["outbox"] = outbox
    for number in range(count):
        outbox.add(f"pre-{number:05d}", "upsert", now=NOW + 10**9 + number)
    setup.manager.commit()
    setup.close()


def seed(db: Any, uid: str) -> None:
    connection = open_conn(db)
    box(connection).add(uid, "upsert", now=NOW)
    connection.manager.commit()
    connection.close()


def test_two_editors_adding_different_uids_both_commit(file_db: Any) -> None:
    prefilled(file_db, 0)
    first, second = open_conn(file_db), open_conn(file_db)
    box(first).add("u1", "upsert", now=NOW)
    box(second).add("u2", "delete", now=NOW)
    first.manager.commit()
    second.manager.commit()  # resolved, not a ConflictError
    check = open_conn(file_db)
    assert {work.uid for work in box(check).claim(10, now=NOW)} == {"u1", "u2"}
    assert box(check).pending_count() == 2
    for connection in (first, second, check):
        connection.close()


def test_install_creates_structure_before_first_write() -> None:
    outbox = Outbox()
    for name in ("jobs", "pending", "by_uid", "dead", "dead_by_uid", "pending_count"):
        assert getattr(outbox, name) is not None


def test_first_key_delete_conflicts_with_a_concurrent_add(file_db: Any) -> None:
    """The BTrees property the queue works around by leaving the removal of
    keys to the sweep (recorded, not required)."""
    from BTrees.OOBTree import OOBTree

    setup = open_conn(file_db)
    tree = setup.root()["tree"] = OOBTree()
    for number in range(20):
        tree[f"k{number:03d}"] = number
    setup.manager.commit()
    remover, adder = open_conn(file_db), open_conn(file_db)
    remover.root()["tree"].pop("k000")
    adder.root()["tree"]["k500"] = 1
    adder.manager.commit()
    with pytest.raises(ConflictError):
        remover.manager.commit()
    for connection in (setup, remover, adder):
        connection.close()


@pytest.mark.parametrize("size", SIZES)
def test_tick_never_conflicts_with_a_concurrent_add(file_db: Any, size: int) -> None:
    """(A) The worker claims and completes or retries while an edit adds
    another uid and commits first: the worker never conflicts."""
    prefilled(file_db, size)
    calls = Calls()
    for number in range(100):
        seed(file_db, f"due-{number:05d}")
        worker, editor = open_conn(file_db), open_conn(file_db)
        works = box(worker).claim(1, now=NOW)
        for work in works:
            if number % 3 == 0:
                box(worker).retry(work, now=NOW, error="OSError", max_attempts=2)
            else:
                box(worker).complete(work)
        box(editor).add(f"edit-{number:05d}", "upsert", now=NOW + 10**10)
        commit(editor, calls, "edit")
        commit(worker, calls, "tick")
        worker.close()
        editor.close()
    summary = calls.summary()
    assert summary["judged"]
    assert summary["counts"]["tick"] == {"committed": 100}
    assert summary["counts"]["edit"] == {"committed": 100}


@pytest.mark.parametrize("size", SIZES)
def test_sweep_of_head_keys_backs_off_and_loses_nothing(
    file_db: Any, size: int
) -> None:
    """(B) A sweep of finished keys at the head is open while an edit adds
    and commits first: the sweep may give way and try again; in the end no
    finished key is left and no live job is lost."""
    prefilled(file_db, size)
    calls = Calls()
    added = []
    for number in range(100):
        seed(file_db, f"due-{number:05d}")
        worker = open_conn(file_db)
        keys = []
        for work in box(worker).claim(1, now=NOW):
            keys.extend(box(worker).keys_of(work))
            box(worker).complete(work)
        commit(worker, calls, "tick")
        worker.close()
        sweeper, editor = open_conn(file_db), open_conn(file_db)
        box(sweeper).sweep(limit=500, keys=keys)
        uid = f"edit-{number:05d}"
        box(editor).add(uid, "upsert", now=NOW + 10**10)
        if commit(editor, calls, "edit"):
            added.append(uid)
        while not commit(sweeper, calls, "sweep"):
            sweeper.close()
            sweeper = open_conn(file_db)
            box(sweeper).sweep(limit=500, keys=keys)
        sweeper.close()
        editor.close()
    summary = calls.summary()
    assert summary["judged"]
    assert summary["counts"]["edit"] == {"committed": 100}
    check = open_conn(file_db)
    outbox = box(check)
    states = outbox.count_states()
    assert states["done"] == 0
    live = {outbox.jobs[key[2]]["uid"] for key in outbox.pending}
    assert set(added) <= live
    assert outbox.pending_count() == states["pending"] == size + 100
    check.close()


@pytest.mark.parametrize("size", SIZES)
def test_sweep_first_then_edit_conflict_rate_is_recorded(
    file_db: Any, size: int, record_property: Any
) -> None:
    """(C) The sweep commits first, the edit after: the edit's conflicts are
    recorded (the publisher retries such a request); nothing is lost."""
    prefilled(file_db, size)
    calls = Calls()
    for number in range(100):
        seed(file_db, f"due-{number:05d}")
        worker = open_conn(file_db)
        keys = []
        for work in box(worker).claim(1, now=NOW):
            keys.extend(box(worker).keys_of(work))
            box(worker).complete(work)
        commit(worker, calls, "tick")
        worker.close()
        sweeper, editor = open_conn(file_db), open_conn(file_db)
        box(sweeper).sweep(limit=500, keys=keys)
        box(editor).add(f"edit-{number:05d}", "upsert", now=NOW + 10**10)
        commit(sweeper, calls, "sweep")
        if not commit(editor, calls, "edit"):
            retry = open_conn(file_db)  # what the publisher's retry does
            box(retry).add(f"edit-{number:05d}", "upsert", now=NOW + 10**10)
            commit(retry, calls, "edit_retry")
            retry.close()
        sweeper.close()
        editor.close()
    summary = calls.summary()
    record_property("calls", summary)
    assert summary["judged"]
    assert summary["counts"].get("edit_retry", {}).get("rolled_back", 0) == 0
    check = open_conn(file_db)
    assert box(check).pending_count() == size + 100
    check.close()


def test_measurement_with_a_missing_end_record_is_not_judged() -> None:
    calls = Calls()
    calls.end("tick", calls.start("tick"), "committed")
    calls.start("tick")  # no end: the run cannot be judged
    assert not calls.summary()["judged"]


def written_trees(connection: Any) -> set[str]:
    outbox = box(connection)
    trees = {"jobs": outbox.jobs, "pending": outbox.pending, "by_uid": outbox.by_uid}
    written = set()
    for obj in connection._registered_objects:
        for name, tree in trees.items():
            if obj is tree or type(obj).__name__.endswith("Bucket"):
                written.add(name if obj is tree else "bucket")
    return written


@pytest.mark.parametrize("action", ["complete", "retry", "dead", "settle"])
def test_tick_writes_no_queue_tree(file_db: Any, action: str) -> None:
    prefilled(file_db, 100)
    seed(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    (work,) = [w for w in outbox.claim(200, now=NOW) if w.uid == "u1"]
    if action == "complete":
        outbox.complete(work)
    elif action == "retry":
        outbox.retry(work, now=NOW, error="OSError", max_attempts=5)
    elif action == "dead":
        outbox.retry(work, now=NOW, error="OSError", max_attempts=1)
    else:
        (taken,) = [w for w in outbox.claim(200, now=NOW) if w.uid == "u1"]
        outbox.complete(taken)
    assert written_trees(connection) == set()
    connection.manager.abort()
    connection.close()


def _dead(db: Any, uid: str, kind: str = "upsert") -> str:
    connection = open_conn(db)
    (work,) = [w for w in box(connection).claim(100, now=NOW) if w.uid == uid]
    box(connection).retry(work, now=NOW, error="OSError", max_attempts=1)
    connection.manager.commit()
    connection.close()
    return work.job_ids[0]


def _sweep_round(db: Any) -> None:
    connection = open_conn(db)
    outbox = box(connection)
    while outbox.sweep(limit=7).more:
        pass
    connection.manager.commit()
    connection.close()


def _restart(db: Any) -> None:
    # A new process: no remembered keys, no round position.
    connection = open_conn(db)
    connection.cacheMinimize()
    connection.close()


@pytest.mark.parametrize(
    "operation", ["body_success", "requeue", "replaced", "cursor_write"]
)
def test_dead_record_is_reclaimed_after_restart(file_db: Any, operation: str) -> None:
    """A dead job whose keys were swept first, then made done by
    another operation, is still removed by a round after a restart."""
    prefilled(file_db, 0)
    seed(file_db, "u1")
    old = _dead(file_db, "u1")
    _sweep_round(file_db)  # the dead job's keys go; its record stays
    connection = open_conn(file_db)
    outbox = box(connection)
    assert outbox.jobs[old]["state"] == "dead"
    if operation == "requeue":
        outbox.requeue_dead(now=NOW, limit=10)
        connection.manager.commit()
    elif operation == "cursor_write":
        # The build cursor wrote the uid's text.
        outbox.body_written("u1")
        connection.manager.commit()
    else:
        outbox.add("u1", "upsert", now=NOW + 1)
        connection.manager.commit()
        if operation == "body_success":
            (work,) = outbox.claim(10, now=NOW + 1)
            outbox.complete(work)
        else:
            (work,) = outbox.claim(10, now=NOW + 1)
            outbox.retry(work, now=NOW + 1, error="OSError", max_attempts=1)
        connection.manager.commit()
    connection.close()
    _restart(file_db)
    _sweep_round(file_db)
    check = open_conn(file_db)
    outbox = box(check)
    assert old not in outbox.jobs
    assert old not in outbox.dead
    assert outbox.dead_by_uid.get("u1") != old
    assert outbox.count_states()["done"] == 0
    if operation == "requeue":
        assert outbox.count_states()["pending"] == 1
        assert body_unsettled(outbox, ["u1"]) == {"u1"}
    elif operation == "replaced":
        assert outbox.count_states()["dead"] == 1
        assert body_unsettled(outbox, ["u1"]) == {"u1"}
    else:
        assert body_unsettled(outbox, ["u1"]) == frozenset()
    check.close()


def test_sweep_walks_jobs_not_only_pending(file_db: Any) -> None:
    prefilled(file_db, 0)
    seed(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    (work,) = outbox.claim(10, now=NOW)
    outbox.complete(work)
    (job_id,) = work.job_ids
    # Keys lost before the record was swept (as after a crash).
    outbox.pending.clear()
    outbox.by_uid.clear()
    connection.manager.commit()
    assert outbox.sweep(limit=100).removed == 1
    connection.manager.commit()
    assert job_id not in outbox.jobs
    connection.close()


def test_pending_count_matches_states(file_db: Any) -> None:
    prefilled(file_db, 0)
    connection = open_conn(file_db)
    outbox = box(connection)

    def check() -> None:
        assert outbox.pending_count() == outbox.count_states()["pending"]

    for number in range(3):
        outbox.add("u1", "upsert", now=NOW + number)
    outbox.add("u2", "upsert", now=NOW)
    connection.manager.commit()
    check()
    works = {w.uid: w for w in outbox.claim(10, now=NOW + 10)}
    outbox.retry(works["u1"], now=NOW, error="OSError", max_attempts=5)  # 3 -> 1
    outbox.retry(works["u2"], now=NOW, error="OSError", max_attempts=1)  # dead
    connection.manager.commit()
    check()
    outbox.requeue_dead(now=NOW, limit=10)
    connection.manager.commit()
    check()
    while outbox.sweep(limit=3).more:
        pass
    connection.manager.commit()
    check()
    connection.close()


def test_claim_looks_past_future_retries(file_db: Any) -> None:
    prefilled(file_db, 0)
    seed(file_db, "waiting")
    seed(file_db, "ready")
    connection = open_conn(file_db)
    outbox = box(connection)
    (first,) = [w for w in outbox.claim(10, now=NOW) if w.uid == "waiting"]
    outbox.retry(first, now=NOW, error="OSError", max_attempts=5)
    connection.manager.commit()
    assert [w.uid for w in outbox.claim(10, now=NOW)] == ["ready"]
    connection.close()


def test_claim_stops_after_skip_max(
    file_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox_module, "CLAIM_SKIP_MAX", 5)
    prefilled(file_db, 0)
    connection = open_conn(file_db)
    outbox = box(connection)
    for number in range(10):
        outbox.add(f"u{number}", "upsert", now=NOW + number)
    connection.manager.commit()
    for work in outbox.claim(8, now=NOW + 100):
        outbox.complete(work)
    connection.manager.commit()
    assert outbox.claim(10, now=NOW + 100) == []  # stopped after 5 finished keys
    assert len(outbox.last_scan) == 5
    outbox.sweep(limit=100, keys=outbox.last_scan)
    connection.manager.commit()
    outbox.sweep(limit=100, keys=None)
    connection.manager.commit()
    assert {w.uid for w in outbox.claim(10, now=NOW + 100)} == {"u8", "u9"}
    connection.close()


def test_claim_stops_after_wait_skip_max(
    file_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox_module, "CLAIM_WAIT_SKIP_MAX", 3)
    prefilled(file_db, 0)
    connection = open_conn(file_db)
    outbox = box(connection)
    for number in range(4):
        outbox.add(f"w{number}", "upsert", now=NOW + number)
    outbox.add("ready", "upsert", now=NOW + 10)
    connection.manager.commit()
    for work in [w for w in outbox.claim(10, now=NOW + 10) if w.uid != "ready"]:
        outbox.retry(work, now=NOW + 10, error="OSError", max_attempts=5)
    connection.manager.commit()
    assert outbox.claim(10, now=NOW + 10) == []  # stopped after 3 waiting
    connection.close()


def test_aborted_sweep_changes_nothing(file_db: Any) -> None:
    prefilled(file_db, 0)
    seed(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    for work in outbox.claim(10, now=NOW):
        outbox.complete(work)
    connection.manager.commit()
    outbox.sweep(limit=100)
    connection.manager.abort()
    assert outbox.count_states()["done"] == 1
    assert len(outbox.pending) == 1
    connection.close()


def test_state_never_returns_to_pending_and_requeue_adds_a_new_job(
    file_db: Any,
) -> None:
    prefilled(file_db, 0)
    seed(file_db, "u1")
    old = _dead(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    outbox.requeue_dead(now=NOW, limit=10)
    connection.manager.commit()
    assert outbox.jobs[old]["state"] == "done"
    (work,) = outbox.claim(10, now=NOW)
    assert old not in work.job_ids
    connection.close()


def test_retry_does_not_rekey(file_db: Any) -> None:
    prefilled(file_db, 0)
    seed(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    keys = list(outbox.pending.keys())
    (work,) = outbox.claim(10, now=NOW)
    outbox.retry(work, now=NOW, error="OSError", max_attempts=5)
    connection.manager.commit()
    assert list(outbox.pending.keys()) == keys
    assert outbox.jobs[work.job_ids[0]]["available_at"] > keys[0][1]
    connection.close()


def test_sweep_rechecks_state_and_keeps_pending(file_db: Any) -> None:
    prefilled(file_db, 0)
    seed(file_db, "u1")
    connection = open_conn(file_db)
    outbox = box(connection)
    keys = list(outbox.pending.keys())
    assert outbox.sweep(limit=100, keys=keys).removed == 0
    assert outbox.count_states()["pending"] == 1
    connection.close()


def test_conflicting_edit_leaves_no_partial_job(file_db: Any) -> None:
    from persistent.mapping import PersistentMapping

    prefilled(file_db, 30)
    setup = open_conn(file_db)
    setup.root()["doc"] = PersistentMapping({"title": "T"})
    setup.manager.commit()
    first, second = open_conn(file_db), open_conn(file_db)
    # Two edits of one document, each queueing its work.
    first.root()["doc"]["title"] = "First"
    box(first).add("u1", "upsert", now=NOW)
    second.root()["doc"]["title"] = "Second"
    box(second).add("u1", "upsert", now=NOW + 1)
    first.manager.commit()
    with pytest.raises(ConflictError):
        second.manager.commit()
    second.manager.abort()
    check = open_conn(file_db)
    outbox = box(check)
    # Only the committed edit's job: no record, key or count of the other.
    assert [
        job["created_at"] for job in outbox.jobs.values() if job["uid"] == "u1"
    ] == [NOW]
    assert sum(1 for uid, _ in outbox.by_uid if uid == "u1") == 1
    assert sum(1 for uid in outbox.pending.values() if uid == "u1") == 1
    assert outbox.pending_count() == outbox.count_states()["pending"] == 31
    # The edit tried again (as the publisher does) adds its job once.
    second.root()["doc"]["title"] = "Second"
    box(second).add("u1", "upsert", now=NOW + 2)
    second.manager.commit()
    check.manager.abort()  # see the new state
    assert outbox.pending_count() == outbox.count_states()["pending"] == 32
    for connection in (setup, first, second, check):
        connection.close()


@pytest.mark.parametrize("first", ["edit", "tick"])
def test_editor_add_and_worker_complete_resolve_or_conflict_cleanly(
    file_db: Any, first: str
) -> None:
    prefilled(file_db, 30)
    seed(file_db, "due")
    worker, editor = open_conn(file_db), open_conn(file_db)
    (work,) = [w for w in box(worker).claim(50, now=NOW + 10**10) if w.uid == "due"]
    box(worker).complete(work)
    box(editor).add("due", "upsert", now=NOW + 10**10 + 1)  # edited again
    order = (editor, worker) if first == "edit" else (worker, editor)
    outcomes = []
    for connection in order:
        try:
            connection.manager.commit()
            outcomes.append("committed")
        except ConflictError:
            connection.manager.abort()
            outcomes.append("rolled_back")
    check = open_conn(file_db)
    outbox = box(check)
    # Whichever order: the queue is consistent, and the new edit is either
    # queued or was rolled back as a whole (and the publisher retries it).
    assert outbox.pending_count() == outbox.count_states()["pending"]
    queued = [
        j for j in outbox.jobs.values() if j["uid"] == "due" and j["state"] == "pending"
    ]
    assert len(queued) == (1 if outcomes[order.index(editor)] == "committed" else 0)
    assert outcomes == ["committed", "committed"]  # resolved, not a conflict
    for connection in (worker, editor, check):
        connection.close()


def test_claim_reaches_live_jobs_after_skip_max_and_restart(
    file_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox_module, "CLAIM_SKIP_MAX", 5)
    prefilled(file_db, 0)
    connection = open_conn(file_db)
    outbox = box(connection)
    for number in range(10):
        outbox.add(f"u{number}", "upsert", now=NOW + number)
    connection.manager.commit()
    for work in outbox.claim(8, now=NOW + 100):
        outbox.complete(work)
    connection.manager.commit()
    assert outbox.claim(10, now=NOW + 100) == []  # stopped after 5 finished keys
    connection.close()
    # A restart: no memory of the keys scanned, only the ZODB.
    restarted = open_conn(file_db)
    restarted.cacheMinimize()
    outbox = box(restarted)
    while outbox.sweep(limit=3, keys=None).more:  # the round, in steps
        restarted.manager.commit()
    restarted.manager.commit()
    assert {w.uid for w in outbox.claim(10, now=NOW + 100)} == {"u8", "u9"}
    restarted.close()
