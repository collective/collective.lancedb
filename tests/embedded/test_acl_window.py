"""An ACL-only write of an old writer never lets a search use an older body.

The merge's generation condition (spec 01 4.3, rule 12) does not stop an
ACL-only write: it copies the body of the row it read and carries its own,
newer generation. What keeps an old body out of searches is the body
version (spec 11, R0): a row whose body version is not the document's is
used by no search, whatever ACL it was given. For an ACL job ``ga``
taken by an old writer X after a body edit ``g3`` (``g3 < ga``), with
the new writer Y writing the body ``v2``, the cases are about the uid's
duty to write its body, not about one job id: a retry keeps one of the
folded jobs, with the folded kind and generation, and finishes the
others, so the body job itself may be done while the duty lives on in
the kept job.

- (a) the duty pending or waiting for a retry in X's snapshot: X folds it
  with ``ga`` into an upsert and reads the body from the object (v2). Also
  when the original body job was finished by a retry that kept another
  job, and when the body reached LanceDB but its tick's ZODB transaction
  aborted (the job is still pending)
- (b) the duty dead: ``ga`` stays ACL-only, and the row it reaches holds
  an older body version than the document's: no search uses it
- (c) the duty being completed by Y while X claims ``ga``: Y writes
  LanceDB before it commits the completion, so X's snapshot still has it
  pending and (a) applies

These rest on two things the tests keep as in production: an edit that
changes the body records its job in the same ZODB transaction (here
``Writers.edit``, as the index queue processor does), and a tick reads the
object and the outbox from one snapshot (one transaction). The backend
alone lets a filter update planned on an older row through (the last
test); the body version keeps that row out of searches.

What is real here: the ZODB (a FileStorage, so the snapshots and the
transaction ids are those of production), the outbox (``claim``,
``_fold``, ``complete``), two ``IndexWorker`` objects with
their own ticks and transactions, and LanceDB through two independent
``EmbeddedBackend`` connections to one directory. What is not: the site
and its documents are the unit tests' fake (a mapping with a body and an
ACL, read as the object), the two workers run in one process (threads),
and X's lease checks are bypassed after Y took the lease over, as an old
writer that passed them before it stopped would go on. The pause between
a writer's plan and its merge fixes the order of the two writers.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping
from tests.unit.test_worker import Clock
from tests.unit.test_worker import Session
from tests.unit.test_worker import Sites
from tests.versions import TEST_VERSION

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import Work
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.indexing.versions import new_body_version
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.security.current import CurrentVersions

SITE = "/a"
TABLE = documents_table_name(SITE)
UID = "doc"
TTL = 60.0


class BodySession(Session):
    """The fake session, writing the document's own body."""

    def build_op(self, work: Work) -> DocumentRecord | Tombstone | FilterUpdate:
        doc = self.docs.get(work.uid)
        if doc is None:
            return Tombstone(self.site_id, work.uid, work.generation)
        filters = FilterColumns(tuple(doc["acl"]), None, None)
        if work.kind == "security_update":
            return FilterUpdate(self.site_id, work.uid, work.generation, filters)
        return DocumentRecord(
            self.site_id,
            work.uid,
            work.generation,
            "T",
            None,
            doc["body"],
            filters,
            # Read in the tick's snapshot, with the body (spec 11 W0).
            body_version=self.outbox.body_versions.setdefault(work.uid, TEST_VERSION),
            body_contract=BODY_CONTRACT,
        )


class BodySites(Sites):
    def open(self, connection: Any, site_id: str) -> Any:
        from contextlib import contextmanager

        @contextmanager
        def opened() -> Iterator[Any]:
            with Sites.open(self, connection, site_id) as session:
                yield BodySession(
                    **{
                        name: getattr(session, name)
                        for name in session.__dataclass_fields__
                    }
                )

        return opened()


class Pauses:
    """Stops the named threads between their plan and their merge."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reached: dict[str, threading.Event] = {}
        self.resume: dict[str, threading.Event] = {}
        real = embedded.plan_batch

        def plan(batch: Any, current: Any) -> Any:
            found = real(batch, current)
            name = threading.current_thread().name
            if name in self.reached:
                self.reached[name].set()
                assert self.resume[name].wait(30), f"{name} was not resumed"
            return found

        monkeypatch.setattr(embedded, "plan_batch", plan)

    def add(self, name: str) -> None:
        self.reached[name] = threading.Event()
        self.resume[name] = threading.Event()


@dataclass
class Writers:
    db: Any
    clock: Clock
    directory: Path
    x: IndexWorker
    y: IndexWorker
    x_backend: EmbeddedBackend
    y_backend: EmbeddedBackend

    def edit(self, **changes: Any) -> None:
        """An edit of the document, recording its job as Plone would."""
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            site = connection.root()["sites"][SITE]
            doc = site["docs"].setdefault(UID, PersistentMapping({"acl": ["a"]}))
            doc.update(changes)
            kind = "upsert" if "body" in changes else "security_update"
            site["outbox"].add(UID, kind, now=int(self.clock() * 1e6))
            if kind == "upsert":
                # A body edit gets a new version in its own transaction (E0).
                site["outbox"].body_versions[UID] = new_body_version()
            manager.commit()
        finally:
            connection.close()

    def outbox(self, change: Any) -> None:
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            change(connection.root()["sites"][SITE]["outbox"])
            manager.commit()
        finally:
            connection.close()

    def body(self) -> str:
        """The body of the document's newest stored row."""
        self.y_backend.refresh(TABLE)
        rows = self.y_backend._rows(self.y_backend._handle(TABLE), f"uid = '{UID}'")
        newest = max(rows, key=lambda row: (str(row["generation"]), row["indexed_at"]))
        return str(newest["body"])

    def usable_body(self) -> str | None:
        """The body a search may use now: the newest stored row that carries
        the current version (spec 11 R0), or None."""
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            versions = connection.root()["sites"][SITE]["outbox"].body_versions
            current = CurrentVersions(versions=dict(versions), contract=BODY_CONTRACT)
        finally:
            manager.abort()
            connection.close()
        self.y_backend.refresh(TABLE)
        rows = [
            row
            for row in self.y_backend._rows(
                self.y_backend._handle(TABLE), f"uid = '{UID}'"
            )
            if current.accepts(row["uid"], row["body_version"], row["body_contract"])
        ]
        if not rows:
            return None
        newest = max(rows, key=lambda row: (str(row["generation"]), row["indexed_at"]))
        return str(newest["body"])

    def in_thread(self, worker: IndexWorker, name: str) -> threading.Thread:
        thread = threading.Thread(target=worker.tick, name=name, daemon=True)
        thread.start()
        return thread


@pytest.fixture
def writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Writers]:
    from ZODB import DB
    from ZODB.FileStorage import FileStorage

    db = DB(FileStorage(str(tmp_path / "Data.fs")))
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    connection.root()["sites"] = PersistentMapping(
        {
            SITE: PersistentMapping(
                {
                    "outbox": Outbox(),
                    "state": WriterState(),
                    "docs": PersistentMapping(),
                }
            )
        }
    )
    manager.commit()
    connection.close()
    clock = Clock()
    directory = tmp_path / "lancedb"
    settings = Settings(role=Role.WRITER, uri=directory, client_home=tmp_path)
    sites = BodySites()
    x_backend, y_backend = EmbeddedBackend(directory), EmbeddedBackend(directory)

    def worker(backend: EmbeddedBackend) -> IndexWorker:
        return IndexWorker(
            db,
            sites,
            settings,
            backend_for=lambda root: backend,
            clock=clock,  # type: ignore[arg-type]
        )

    found = Writers(
        db, clock, directory, worker(x_backend), worker(y_backend), x_backend, y_backend
    )
    # The body v1 is written and done; X holds the lease.
    found.edit(body="v1 old confidential body")
    found.x.tick()
    assert found.body() == "v1 old confidential body"
    yield found
    x_backend.close()
    y_backend.close()
    db.close()


def lose_lease(writers: Writers, monkeypatch: pytest.MonkeyPatch) -> None:
    """X's lease expires and Y takes it; X goes on as if it still held it."""
    writers.clock.now += TTL + 1
    monkeypatch.setattr(writers.x, "_hold_lease", lambda now: True)
    monkeypatch.setattr(writers.x, "_check_write_time", lambda now: None)


def x_reads_then_y_writes(writers: Writers, pauses: Pauses) -> None:
    """X takes its work, reads the rows and stops before its merge; Y runs
    a whole tick (taking the lease over); X goes on."""
    pauses.add("x")
    x = writers.in_thread(writers.x, "x")
    assert pauses.reached["x"].wait(30), "X did not reach its write"
    writers.y.tick()
    pauses.resume["x"].set()
    x.join(30)
    assert not x.is_alive()


def test_a_pending_body_job_is_folded_into_the_acl_job(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) g3 pending in X's snapshot.
    writers.edit(body="v2 current public body")  # g3
    writers.edit(acl=["a", "new-reader"])  # ga > g3
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_a_body_job_waiting_for_a_retry_is_folded_into_the_acl_job(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) g3 waiting for a retry: not available, still pending and folded.
    writers.edit(body="v2 current public body")  # g3

    def wait(outbox: Outbox) -> None:
        (work,) = outbox.claim(10, now=int(writers.clock() * 1e6))
        assert outbox.retry(
            work, now=int(writers.clock() * 1e6), error="OSError", max_attempts=5
        )

    writers.outbox(wait)
    writers.edit(acl=["a", "new-reader"])  # ga
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_a_dead_body_job_then_a_grant_never_shows_the_old_body(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (b) g3 dead, then a grant. Whether the ACL job writes the body or
    # only the filters, the stored row's body is not the current version's
    # unless it is v2: a search never uses the older body (R0).
    writers.edit(body="v2 current public body")  # g3

    def kill(outbox: Outbox) -> None:
        (work,) = outbox.claim(10, now=int(writers.clock() * 1e6))
        assert not outbox.retry(
            work, now=int(writers.clock() * 1e6), error="OSError", max_attempts=1
        )

    writers.outbox(kill)
    writers.edit(acl=["a", "new-reader"])  # ga
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.usable_body() in (None, "v2 current public body")


def test_a_body_job_being_completed_is_still_pending_for_the_acl_job(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (c) Y is completing g3 (stopped between its plan and its merge) when
    # ga is recorded and X takes it. Y commits the completion only after
    # its write, so X's snapshot has g3 pending; X reads the old row before
    # Y's write lands, and still writes v2. The clock is moved past W3's
    # window (two lease lifetimes after Y's takeover, kept in the site's
    # state) first: W3 would make X's ACL job an upsert too, and this test
    # is about the order of Y's write and its completion.
    pauses = Pauses(monkeypatch)
    writers.edit(body="v2 current public body")  # g3
    writers.clock.now += TTL + 1  # Y takes the lease over
    pauses.add("y")
    y = writers.in_thread(writers.y, "y")
    assert pauses.reached["y"].wait(30), "Y did not reach its write"
    writers.clock.now += 2 * TTL + 1
    writers.edit(acl=["a", "new-reader"])  # ga
    monkeypatch.setattr(writers.x, "_hold_lease", lambda now: True)
    monkeypatch.setattr(writers.x, "_check_write_time", lambda now: None)
    pauses.add("x")
    x = writers.in_thread(writers.x, "x")
    assert pauses.reached["x"].wait(30), "X did not reach its write"
    pauses.resume["y"].set()
    y.join(30)
    pauses.resume["x"].set()
    x.join(30)
    assert not x.is_alive() and not y.is_alive()
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_limit_a_dead_mark_removed_by_hand_lets_the_old_body_through(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded limit (spec 07 5.7), not a guarantee: no action of the
    package removes a dead body job without queueing the body again
    (``requeue_dead`` adds a new job). If the dead mark is removed by hand,
    nothing tells X that the row's body is not the object's: X writes the
    ACL-only update on the old body, and the old body stays with the new
    ACL until the document is written again."""
    writers.edit(body="v2 current public body")  # g3

    def kill_and_forget(outbox: Outbox) -> None:
        (work,) = outbox.claim(10, now=int(writers.clock() * 1e6))
        assert not outbox.retry(
            work, now=int(writers.clock() * 1e6), error="OSError", max_attempts=1
        )
        outbox.dead_by_uid.pop(UID)

    writers.outbox(kill_and_forget)
    writers.edit(acl=["a", "new-reader"])  # ga
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.body() == "v1 old confidential body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_a_body_job_finished_by_a_retry_keeps_its_duty_in_the_kept_job(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) The body job g3 and an ACL job gb were folded and failed once: the
    # retry kept gb's job, as an upsert at gb, and finished g3's job. g3's
    # job is done without a LanceDB write; the duty is gb's job's.
    writers.edit(body="v2 current public body")  # g3
    writers.edit(acl=["a", "editor"])  # gb

    def fail_once(outbox: Outbox) -> None:
        (work,) = outbox.claim(10, now=int(writers.clock() * 1e6))
        assert work.kind == "upsert"
        assert outbox.retry(
            work, now=int(writers.clock() * 1e6), error="OSError", max_attempts=5
        )
        done = [job for job in work.job_ids if outbox.jobs[job]["state"] != "pending"]
        assert len(done) == 1  # one of the two jobs was finished

    writers.outbox(fail_once)
    writers.edit(acl=["a", "new-reader"])  # ga
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_a_body_written_by_an_aborted_tick_is_still_pending(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) A tick wrote the body v2 to LanceDB, then its ZODB transaction
    # aborted: the job is still pending, and the next ACL job folds it.
    from ZODB.POSException import ConflictError

    writers.edit(body="v2 current public body")  # g3

    def conflict(*args: Any) -> None:
        raise ConflictError

    writers.x.sites.on_apply = conflict  # type: ignore[attr-defined]
    writers.x.tick()
    writers.x.sites.on_apply = None  # type: ignore[attr-defined]
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"

    def pending(outbox: Outbox) -> None:
        assert outbox.stats().pending == 1

    writers.outbox(pending)
    writers.edit(acl=["a", "new-reader"])  # ga
    lose_lease(writers, monkeypatch)
    x_reads_then_y_writes(writers, Pauses(monkeypatch))
    assert writers.body() == "v2 current public body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"


def test_the_backend_alone_lets_a_filter_update_planned_on_an_older_row_through(
    writers: Writers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a guarantee of the backend: the merge's condition compares
    generations only. A filter update at ``ga`` planned on the row of v1,
    merged after v2 was stored at ``g3 < ga``, puts v1 back with the new
    ACL. The worker does not produce this input (the tests above); this
    pins where the protection is."""
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.backend.records import WriteBatch

    pauses = Pauses(monkeypatch)
    pauses.add("filter")
    found: dict[str, Any] = {}
    # Generations after the stored row's (a real transaction id).
    writers.y_backend.refresh(TABLE)
    (row,) = writers.y_backend._rows(writers.y_backend._handle(TABLE), f"uid = '{UID}'")
    g1 = int(str(row["generation"]), 16)
    g = {"g3": f"{g1 + 1:016x}", "ga": f"{g1 + 2:016x}"}
    when = datetime(2026, 11, 20, tzinfo=UTC)
    update = FilterUpdate(
        SITE, UID, g["ga"], FilterColumns(("a", "new-reader"), None, None)
    )

    def run() -> None:
        found["outcome"] = writers.x_backend.apply(
            TABLE, WriteBatch(filter_updates=(update,), indexed_at=when)
        ).outcomes[UID]

    thread = threading.Thread(target=run, name="filter", daemon=True)
    thread.start()
    assert pauses.reached["filter"].wait(30)
    # The edit to v2 gives the document a new version (E0).
    v2 = new_body_version()
    writers.outbox(lambda outbox: outbox.body_versions.__setitem__(UID, v2))
    body = DocumentRecord(
        SITE,
        UID,
        g["g3"],
        "T",
        None,
        "v2 current public body",
        FilterColumns(("a",), None, None),
        body_version=v2,
        body_contract=BODY_CONTRACT,
    )
    stored = writers.y_backend.apply(
        TABLE, WriteBatch(upserts=(body,), indexed_at=when)
    )
    assert stored.outcomes[UID] is Outcome.WRITTEN  # v2 is stored at g3 ...
    pauses.resume["filter"].set()
    thread.join(30)
    # ... and the filter update at ga, planned on v1's row, puts v1 back.
    assert found["outcome"] is Outcome.WRITTEN
    assert writers.body() == "v1 old confidential body"
    # Whatever is stored, a search never uses the older body (R0).
    assert writers.usable_body() != "v1 old confidential body"
