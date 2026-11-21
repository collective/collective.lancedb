"""The worker's core without Plone: FileStorage, the fake backend and a
synthetic site source whose documents live in the ZODB root."""

from __future__ import annotations

import errno
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping
from tests.versions import ANY_ROW
from tests.versions import TEST_VERSION

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import Work
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from collective.lancedb.store import STORE_KEY
from collective.lancedb.store import StoreCheck

T0 = 1_800_000_000.0


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


@dataclass
class Session:
    site_id: str
    table: TableName
    outbox: Outbox
    state: WriterState
    docs: Any
    hook: Callable[[Work], None] | None = None

    def build_op(self, work: Work) -> DocumentRecord | Tombstone | FilterUpdate:
        if self.hook is not None:
            self.hook(work)
        doc = self.docs.get(work.uid)
        if doc is None:
            return Tombstone(self.site_id, work.uid, work.generation)
        if doc.get("broken"):
            raise ValueError("cannot extract")
        filters = FilterColumns(tuple(doc["acl"]), None, None)
        if work.kind == "security_update":
            return FilterUpdate(self.site_id, work.uid, work.generation, filters)
        return DocumentRecord(
            self.site_id,
            work.uid,
            work.generation,
            doc["title"],
            None,
            "B",
            filters,
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )

    calls: list[str] = field(default_factory=list)
    uid_index: bool = True

    begin: Callable[[Any, int], None] | None = None
    #: The site's mapping in the ZODB: the table marks live there, so
    #: they follow the tick's transaction like the manifest does.
    site: Any = None
    on_previous: Callable[[], None] | None = None
    after: Callable[..., bool] | None = None
    #: The settings a test gave the worker's schedule: the site's default.
    upkeep: UpkeepSettings | None = None
    #: Called by after_apply with (session, backend, batch, result).
    on_apply: Callable[..., None] | None = None

    def after_apply(self, backend: Any, batch: Any, result: Any) -> Any:
        self.calls.append("after_apply")
        if self.on_apply is not None:
            return self.on_apply(self, backend, batch, result)
        return None

    def after_apply_failed(self, error: BaseException, batch: Any, result: Any) -> None:
        self.calls.append(f"after_apply_failed:{type(error).__name__}")
        failed = self.site.get("apply_failed", ())
        written = tuple(sorted(result.outcomes))
        self.site["apply_failed"] = (*failed, (type(error).__name__, written))

    def derived_tables(self) -> tuple[TableName, ...]:
        derived: tuple[TableName, ...] = tuple(self.site.get("derived", ()))
        return derived

    def upkeep_settings(self) -> UpkeepSettings:
        settings: UpkeepSettings = (
            self.site.get("upkeep") or self.upkeep or UpkeepSettings()
        )
        return settings

    def after_commit(self, backend: Any, state: Any, **kwargs: Any) -> bool:
        self.calls.append("after_commit")
        if self.after is None:
            return False
        return self.after(self, backend, state, **kwargs)

    def writes_held(self) -> str | None:
        held: str | None = self.site.get("held")
        return held

    def table_needs_reset(self) -> bool:
        return bool(self.site.get("fresh_pending", False))

    def on_table_reset(self) -> None:
        self.calls.append("on_table_reset")
        self.site["fresh_pending"] = False

    def previous_table(self) -> TableName | None:
        self.calls.append("previous_table")
        if self.on_previous is not None:
            self.on_previous()
        previous: TableName | None = self.site.get("previous")
        return previous

    def take_requests(self) -> list[str]:
        self.calls.append("take_requests")
        taken = list(self.site.get("requests", ()))
        if taken:
            self.site["requests"] = ()
        return taken

    def record_result(self, action: str, *, ok: bool, detail: str) -> None:
        self.site["results"] = (*self.site.get("results", ()), (action, ok, detail))

    def begin_tick(self, now_us: int) -> None:
        self.calls.append("begin_tick")
        if self.begin is not None:
            self.begin(self, now_us)

    def build_uids(self, after: str | None, limit: int) -> list[str]:
        from collective.lancedb.indexing.worker import BuildUnavailable

        if not self.uid_index:
            raise BuildUnavailable("uid_index_missing")
        uids = sorted(self.docs)
        if after is not None:
            uids = [uid for uid in uids if uid > after]
        return uids[:limit]

    def on_table_created(self) -> None:
        self.calls.append(f"table_created:{self.site_id}")

    def on_build_finished(self) -> None:
        self.calls.append("finished")

    def on_build_failed(self, reason: str) -> None:
        self.calls.append(f"failed:{reason}")


class Sites:
    def __init__(self) -> None:
        self.hook: Callable[[Work], None] | None = None
        self.fail: set[str] = set()
        self.calls: list[str] = []
        self.uid_index = True
        self.begin: Callable[[Any, int], None] | None = None
        self.on_previous: Callable[[], None] | None = None
        self.after: Callable[..., bool] | None = None
        self.upkeep: UpkeepSettings | None = None
        self.on_apply: Callable[..., None] | None = None

    def site_ids(self, connection: Any) -> list[str]:
        return sorted(connection.root()["sites"])

    @contextmanager
    def open(self, connection: Any, site_id: str) -> Iterator[Session]:
        if site_id in self.fail:
            raise RuntimeError("this site cannot be opened")
        site = connection.root()["sites"][site_id]
        yield Session(
            site_id,
            site.get("table") or documents_table_name(site_id),
            site["outbox"],
            site["state"],
            site["docs"],
            self.hook,
            self.calls,
            self.uid_index,
            self.begin,
            site,
            self.on_previous,
            self.after,
            self.upkeep,
            self.on_apply,
        )


@dataclass
class World:
    db: Any
    backend: FakeBackend
    sites: Sites
    clock: Clock
    settings: Settings

    def worker(self, **kwargs: Any) -> IndexWorker:
        if "upkeep" in kwargs:
            self.sites.upkeep = kwargs["upkeep"].settings
        return IndexWorker(
            self.db,
            self.sites,  # type: ignore[arg-type]
            self.settings,
            backend_for=lambda root: self.backend,
            clock=self.clock,
            **kwargs,
        )

    @contextmanager
    def edit(self) -> Iterator[Any]:
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        try:
            yield connection.root()["sites"]
            manager.commit()
        finally:
            connection.close()

    def save(self, site: str, uid: str, title: str = "T", **extra: Any) -> None:
        with self.edit() as sites:
            sites[site]["docs"][uid] = PersistentMapping(
                {"title": title, "acl": ["a"], **extra}
            )
            sites[site]["outbox"].add(uid, "upsert", now=int(self.clock() * 1e6))

    def read(self, site: str) -> Any:
        manager = transaction.TransactionManager()
        connection = self.db.open(transaction_manager=manager)
        return connection.root()["sites"][site]

    def rows(self, site: str, *uids: str) -> dict[str, Any]:
        table = documents_table_name(site)
        if not self.backend.table_exists(table):
            return {}
        rows: dict[str, Any] = self.backend.row_states(table, list(uids))
        return rows


@pytest.fixture
def world(file_db: Any, tmp_path: Path) -> World:
    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    sites = PersistentMapping()
    for site in ("/a", "/b"):
        sites[site] = PersistentMapping(
            {"outbox": Outbox(), "state": WriterState(), "docs": PersistentMapping()}
        )
    connection.root()["sites"] = sites
    manager.commit()
    connection.close()
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    return World(file_db, FakeBackend(), Sites(), Clock(), settings)


def test_tick_writes_completes_and_publishes(world: World) -> None:
    world.save("/a", "u1", "One")
    world.save("/b", "u2", "Two")
    worker = world.worker()
    assert worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}
    assert set(world.rows("/b", "u2")) == {"u2"}
    site = world.read("/a")
    assert site["outbox"].stats().pending == 0
    published = site["state"].published()
    assert published.table == documents_table_name("/a")
    assert published.version == world.backend.version(documents_table_name("/a"))
    status = worker.status()
    assert status.holds_lease and status.rows_written == 2
    assert not worker.tick()  # nothing left


def test_first_writer_binds_the_empty_store(world: World) -> None:
    world.save("/a", "u1")
    world.worker().tick()
    assert STORE_KEY in world.db.open().root()


def test_generation_written_is_the_jobs_transaction(world: World) -> None:
    world.save("/a", "u1")
    work = world.read("/a")["outbox"].claim(10, now=10**18)[0]
    world.worker().tick()
    assert world.rows("/a", "u1")["u1"].generation == work.generation


def test_tick_without_lease_writes_nothing(world: World) -> None:
    world.save("/a", "u1")
    lease.acquire(world.db, "another-process", now=T0, ttl=60)
    worker = world.worker()
    assert not worker.tick()
    assert world.rows("/a", "u1") == {}
    assert not worker.status().holds_lease


def test_extraction_failure_retries_only_that_job(world: World) -> None:
    world.save("/a", "good")
    world.save("/a", "bad", broken=True)
    world.worker().tick()
    assert set(world.rows("/a", "good", "bad")) == {"good"}
    outbox = world.read("/a")["outbox"]
    (job,) = [job for job in outbox.jobs.values() if job["state"] == "pending"]
    assert (job["uid"], job["attempts"], job["last_error"]) == ("bad", 1, "ValueError")


def test_conflict_is_counted_and_redone_with_the_same_generation(world: World) -> None:
    world.save("/a", "u1")
    generation = world.read("/a")["outbox"].claim(10, now=10**18)[0].generation

    def edit_state(work: Work) -> None:
        world.sites.hook = None
        with world.edit() as sites:
            # Another transaction changes the object the tick will publish to.
            sites["/a"]["state"].bump_epoch()

    world.sites.hook = edit_state
    worker = world.worker()
    worker.tick()
    status = worker.status()
    assert status.conflicts == 1
    assert status.last_error is None
    assert world.read("/a")["outbox"].stats().pending == 1  # undone with the tick
    worker.tick()
    assert world.read("/a")["outbox"].stats().pending == 0
    assert world.rows("/a", "u1")["u1"].generation == generation


def test_repeated_conflicts_halve_the_batch(world: World) -> None:
    for number in range(8):
        world.save("/a", f"u{number}")
    calls = {"n": 0}

    def edit_state(work: Work) -> None:
        calls["n"] += 1
        with world.edit() as sites:
            sites["/a"]["state"].bump_epoch()

    world.sites.hook = edit_state
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=8))
    for _ in range(3):
        worker.tick()
    assert worker.status().conflicts == 3
    assert worker._counters.site_batch["/a"] == 4


def test_no_write_when_lease_remaining_is_short(world: World) -> None:
    worker = world.worker()
    world.save("/a", "u0")
    worker.tick()  # the table exists: the check right before apply decides
    world.save("/a", "u1")

    def lose_the_lease(work: Work) -> None:
        world.clock.now = T0 + 45  # 15 s left, less than the write margin
        manager = transaction.TransactionManager()
        connection = world.db.open(transaction_manager=manager)
        connection.root()[lease.LEASE_KEY] = PersistentMapping(
            {"owner": "another-process", "until": T0 + 500, "acquired_at": T0}
        )
        manager.commit()
        connection.close()

    world.sites.hook = lose_the_lease
    assert not worker.tick()
    assert world.rows("/a", "u1") == {}
    assert world.read("/a")["outbox"].stats().pending == 1


class Refusing(FakeBackend):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    def apply(self, table: Any, batch: Any) -> Any:
        raise BackendError("write failed") from self.error


def test_write_refused_releases_lease_and_blocks(world: World) -> None:
    world.backend = Refusing(OSError(errno.EROFS, "Read-only file system"))
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    assert lease.read(world.db) is None
    assert worker.status().blocked_reason == "write_refused"
    world.clock.now += 30
    worker.tick()
    assert lease.read(world.db) is None
    assert world.read("/a")["outbox"].stats().pending == 1


def test_backend_error_does_not_count_attempts(world: World) -> None:
    world.backend = Refusing(RuntimeError("lance error"))
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    (job,) = world.read("/a")["outbox"].jobs.values()
    assert (job["attempts"], job["state"]) == (0, "pending")
    assert worker.status().holds_lease
    assert worker.status().last_error == "BackendError"


def test_ttl_must_be_three_write_margins() -> None:
    with pytest.raises(ValueError):
        WorkerSettings(lease_ttl=59, write_margin=20)
    WorkerSettings(lease_ttl=60, write_margin=20)


def test_reader_never_acquires(world: World) -> None:
    world.save("/a", "u1")
    world.settings = Settings(
        role=Role.READER, uri=world.settings.uri, client_home=world.settings.client_home
    )
    worker = world.worker()
    assert not worker.tick()
    assert lease.read(world.db) is None
    assert worker.status().blocked_reason == "not_writer"


def test_a_writer_on_a_network_filesystem_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A network file system is not refused: one writer process per directory
    # is a rule of the deployment (docs/zeo.md), not a check of the worker.
    from collective.lancedb import store

    monkeypatch.setattr(store, "filesystem_type", lambda path, **kw: "nfs4")
    world.save("/a", "u1")
    worker = world.worker()
    assert worker.tick()
    status = worker.status()
    assert status.blocked_reason is None
    # Shown on the status page under worker.store.
    assert status.store is not None and status.store.filesystem == "nfs4"
    assert lease.read(world.db) is not None
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_without_a_role_set_a_process_on_a_network_filesystem_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default role is writer, on a network file system too: a process
    # that must not write has to be given the role reader.
    from collective.lancedb import store
    from collective.lancedb.config import URI_ENV
    from collective.lancedb.config import load_settings

    monkeypatch.setattr(store, "filesystem_type", lambda path, **kw: "nfs4")
    world.settings = load_settings(
        {URI_ENV: str(world.settings.uri)}, client_home=world.settings.client_home
    )
    assert world.settings.role is Role.WRITER
    world.save("/a", "u1")
    worker = world.worker()
    assert worker.tick()
    assert set(world.rows("/a", "u1")) == {"u1"}


@pytest.mark.parametrize("check", ["store_id_mismatch", "not_writable"])
def test_a_network_filesystem_keeps_the_other_checks(
    world: World, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    import dataclasses

    from collective.lancedb import store

    real = store.check_store

    def on_nfs(db: Any, settings: Any) -> Any:
        report = dataclasses.replace(real(db, settings), filesystem="nfs4")
        if check == "store_id_mismatch":
            report = dataclasses.replace(report, check=StoreCheck.ID_MISMATCH)
        return report

    monkeypatch.setattr(store, "check_store", on_nfs)
    if check == "not_writable":
        monkeypatch.setattr(store, "probe_writable", lambda path: False)
    world.save("/a", "u1")
    worker = world.worker()
    assert not worker.tick()
    assert worker.status().blocked_reason == check
    assert lease.read(world.db) is None


def test_store_id_mismatch_blocks_writer(world: World) -> None:
    from collective.lancedb.store import write_marker

    assert world.settings.uri is not None
    write_marker(world.settings.uri, "id-on-disk")
    manager = transaction.TransactionManager()
    connection = world.db.open(transaction_manager=manager)
    connection.root()[STORE_KEY] = PersistentMapping(
        {"store_id": "id-in-zodb", "path": str(world.settings.uri)}
    )
    manager.commit()
    connection.close()
    worker = world.worker()
    assert not worker.tick()
    assert worker.status().blocked_reason == "store_id_mismatch"


def test_one_site_failure_does_not_stop_others(world: World) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    world.sites.fail = {"/a"}
    worker = world.worker()
    worker.tick()
    assert set(world.rows("/b", "u2")) == {"u2"}
    assert worker.status().last_error == "RuntimeError"


def test_maintenance_runs_when_due(world: World) -> None:
    world.save("/a", "u1")
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1))
    worker = world.worker(upkeep=upkeep)
    worker.tick()  # creates the table and seeds the count
    world.save("/a", "u2")
    worker.tick()
    table = documents_table_name("/a")
    assert world.backend.unindexed_rows(table) == 0
    assert world.read("/a")["state"].published().version == world.backend.version(table)


def test_stop_releases_lease(world: World) -> None:
    world.save("/a", "u1")
    worker = world.worker()
    worker.start()
    try:
        for _ in range(100):
            if world.rows("/a", "u1"):
                break
            import time

            time.sleep(0.05)
    finally:
        worker.stop(timeout=10)
    assert world.rows("/a", "u1")
    assert lease.read(world.db) is None


# -- the build of the whole index ---------------------------------------------


def build_calls(world: World) -> list[str]:
    return [
        call
        for call in world.sites.calls
        if call == "finished" or call.startswith("failed:")
    ]


def put_docs(world: World, site: str, count: int, **extra: Any) -> list[str]:
    uids = []
    with world.edit() as sites:
        for number in range(count):
            uid = f"d{number:03d}"
            sites[site]["docs"][uid] = PersistentMapping(
                {"title": f"Doc {number}", "acl": ["a"], **extra}
            )
            uids.append(uid)
    return uids


def request_build(world: World, site: str, *, restart: bool = False) -> bool:
    with world.edit() as sites:
        started: bool = sites[site]["outbox"].request_build(
            now=int(world.clock() * 1e6), restart=restart
        )
    return started


def test_build_writes_every_document_with_the_build_generation(world: World) -> None:
    uids = put_docs(world, "/a", 7)
    request_build(world, "/a")
    generation = world.read("/a")["outbox"].build_generation()
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=3))
    for _ in range(4):
        worker.tick()
    rows = world.rows("/a", *uids)
    assert set(rows) == set(uids)
    assert {row.generation for row in rows.values()} == {generation}
    assert world.read("/a")["outbox"].build_progress() is None
    assert build_calls(world) == ["finished"]  # notified once


def test_cursor_waits_for_the_committed_generation(world: World) -> None:
    put_docs(world, "/a", 2)
    with world.edit() as sites:
        outbox = sites["/a"]["outbox"]
        outbox.request_build(now=0)
        # Made in this transaction: no generation yet.
        assert outbox.build_generation() is None
    assert world.read("/a")["outbox"].build_generation() is not None


def test_regular_jobs_go_before_the_build_cursor(world: World) -> None:
    put_docs(world, "/a", 5)
    request_build(world, "/a")
    world.save("/a", "zz-edit", "Edited")
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=2))
    worker.tick()
    progress = world.read("/a")["outbox"].build_progress()
    assert set(world.rows("/a", "zz-edit")) == {"zz-edit"}
    assert progress.done == 1  # one slot left for the cursor


def test_edit_after_build_start_wins(world: World) -> None:
    put_docs(world, "/a", 1)
    request_build(world, "/a")
    with world.edit() as sites:
        sites["/a"]["docs"]["d000"]["title"] = "Edited later"
        sites["/a"]["outbox"].add("d000", "upsert", now=int(world.clock() * 1e6))
    edit_generation = world.read("/a")["outbox"].claim(10, now=10**18)[0].generation
    world.worker().tick()
    assert world.rows("/a", "d000")["d000"].generation == edit_generation


def test_same_uid_in_jobs_and_cursor_is_written_once_as_upsert(world: World) -> None:
    put_docs(world, "/a", 3)
    request_build(world, "/a")
    with world.edit() as sites:
        sites["/a"]["outbox"].add("d001", "security_update", now=0)
    worker = world.worker()
    worker.tick()  # the backend would refuse the same uid twice
    rows = world.rows("/a", "d000", "d001", "d002")
    assert set(rows) == {"d000", "d001", "d002"}
    assert world.read("/a")["outbox"].count_states()["pending"] == 0


def test_request_build_while_running_is_noop(world: World) -> None:
    assert request_build(world, "/a")
    assert not request_build(world, "/a")
    assert request_build(world, "/a", restart=True)
    progress = world.read("/a")["outbox"].build_progress()
    assert progress is not None and progress.restart


def test_unreadable_build_uid_becomes_a_job_and_build_waits_for_it(
    world: World,
) -> None:
    put_docs(world, "/a", 2)
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = True
    request_build(world, "/a")
    worker = world.worker()
    worker.tick()  # cursor reaches the end; d001 waits as a retry uid
    outbox = world.read("/a")["outbox"]
    # The sweep's transaction moved it into an ordinary job.
    assert outbox.count_states()["pending"] == 1
    assert not outbox.build_retries_pending()
    assert outbox.build_progress() is not None  # not finished yet
    assert outbox.build_progress().failed == 1
    worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None
    assert build_calls(world) == ["finished"]


def test_build_unavailable_fails_the_build_and_calls_the_hook(world: World) -> None:
    put_docs(world, "/a", 2)
    request_build(world, "/a")
    world.sites.uid_index = False
    world.worker().tick()
    progress = world.read("/a")["outbox"].build_progress()
    assert progress.error == "uid_index_missing"
    assert build_calls(world) == ["failed:uid_index_missing"]
    # A failed build starts again with request_build.
    assert request_build(world, "/a")
    assert world.read("/a")["outbox"].build_progress().error is None


def test_begin_tick_is_called_once_per_site_tick_only(world: World) -> None:
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()  # a tick with work (then a sweep and a post-commit step)
    worker.tick()  # a tick without work
    # One call per site per tick; the sweep's and other sessions never call.
    assert world.sites.calls.count("begin_tick") == 4


def test_begin_tick_runs_before_claim_in_the_tick_transaction(world: World) -> None:
    world.save("/a", "u1")
    order: list[str] = []
    world.sites.begin = lambda session, now_us: (
        order.append("begin_tick"),
        session.state.bump_epoch(),  # a write in the tick's transaction
    )
    world.sites.hook = lambda work: order.append("build_op")
    world.worker().tick()
    assert order[:2] == ["begin_tick", "build_op"]
    assert world.read("/a")["state"].epoch == 1  # committed with it


def test_build_started_in_begin_tick_advances_on_the_next_tick(world: World) -> None:
    put_docs(world, "/a", 3)

    def start(session: Any, now_us: int) -> None:
        session.outbox.request_build(now=now_us)
        world.sites.begin = None  # only once

    world.sites.begin = start
    worker = world.worker()
    worker.tick()
    progress = world.read("/a")["outbox"].build_progress()
    assert progress is not None and progress.done == 0  # not in the same tick
    worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None
    assert set(world.rows("/a", "d000", "d001", "d002")) == {"d000", "d001", "d002"}


@pytest.mark.parametrize("job_first", [True, False], ids=["job-older", "job-newer"])
def test_merged_uid_extraction_failure_keeps_the_job_and_advances_the_cursor(
    world: World, job_first: bool
) -> None:
    put_docs(world, "/a", 3)

    def add_failing_job() -> None:
        with world.edit() as sites:
            sites["/a"]["docs"]["d001"]["broken"] = True
            sites["/a"]["outbox"].add("d001", "security_update", now=0)

    if job_first:
        add_failing_job()
        request_build(world, "/a")  # the build's generation is the larger
    else:
        request_build(world, "/a")
        add_failing_job()
    world.save("/a", "zz-other")
    worker = world.worker()
    worker.tick()
    assert worker.status().last_error is None
    outbox = world.read("/a")["outbox"]
    (job,) = [r for r in outbox.jobs.values() if r["state"] == "pending"]
    # Retried with the raised kind; the cursor moved; not counted as failed.
    assert (job["uid"], job["kind"], job["attempts"]) == ("d001", "upsert", 1)
    assert set(world.rows("/a", "d000", "d002", "zz-other")) == {
        "d000",
        "d002",
        "zz-other",
    }
    progress = outbox.build_progress()
    assert progress is None or progress.failed == 0


def test_idle_site_is_maintained_after_max_age(world: World) -> None:
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=3600))
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    world.save("/a", "u2")
    worker.tick()
    table = documents_table_name("/a")
    assert world.backend.unindexed_rows(table) > 0
    for _ in range(3):
        world.clock.now += 4000  # no new work; the rows wait unindexed
        worker.tick()
    assert world.backend.unindexed_rows(table) == 0


def test_restarted_worker_seeds_and_maintains_an_idle_site(world: World) -> None:
    world.save("/a", "u1")
    first = world.worker()
    first.tick()
    first.stop()
    table = documents_table_name("/a")
    assert world.backend.unindexed_rows(table) > 0
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=1000, optimize_max_age=60))
    second = world.worker(upkeep=upkeep)
    second.tick()  # no work: seeds the count from the table
    world.clock.now += 61
    second.tick()
    assert world.backend.unindexed_rows(table) == 0


def test_security_update_during_restart_build_stays_an_acl_update(
    world: World,
) -> None:
    put_docs(world, "/a", 3)
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=1))
    assert request_build(world, "/a", restart=True)
    worker.tick()  # the build's generation is known from here
    with world.edit() as sites:
        sites["/a"]["outbox"].add("d002", "security_update", now=0)
    kinds: dict[str, str] = {}
    world.sites.hook = lambda work: kinds.setdefault(work.uid, work.kind)
    # A batch of one: the job fills the tick, so no cursor page meets it.
    # Rows of an older body are used by no search:
    # the ACL change stays one.
    worker.tick()
    assert kinds == {"d002": "security_update"}


def bump_epoch_elsewhere(world: World) -> None:
    """Another transaction changes the state the tick publishes to."""
    with world.edit() as sites:
        sites["/a"]["state"].bump_epoch()


def test_aborted_build_start_is_redone_on_the_next_tick(world: World) -> None:
    uids = put_docs(world, "/a", 3)
    world.save("/a", "zz-edit")  # the tick writes, so it publishes

    def start(session: Any, now_us: int) -> None:
        if session.site_id != "/a" or "finished" in session.calls:
            return
        if session.outbox.build_progress() is None:
            session.outbox.request_build(now=now_us)

    def conflict_once(work: Work) -> None:
        world.sites.hook = None
        bump_epoch_elsewhere(world)

    world.sites.begin = start
    world.sites.hook = conflict_once
    worker = world.worker()
    worker.tick()
    assert worker.status().conflicts == 1
    # The start was undone with the tick.
    assert world.read("/a")["outbox"].build_progress() is None
    for _ in range(3):
        worker.tick()
    outbox = world.read("/a")["outbox"]
    assert outbox.build_progress() is None
    assert build_calls(world) == ["finished"]
    rows = world.rows("/a", *uids, "zz-edit")
    assert set(rows) == {*uids, "zz-edit"}


def test_merged_uid_commit_abort_redoes_the_merge(world: World) -> None:
    put_docs(world, "/a", 3)
    with world.edit() as sites:
        sites["/a"]["outbox"].add("d001", "security_update", now=0)
    request_build(world, "/a")
    generation = world.read("/a")["outbox"].build_generation()
    kinds: list[tuple[str, str]] = []

    def conflict_once(work: Work) -> None:
        if work.uid != "d001":
            return
        kinds.append((work.uid, work.kind))
        if len(kinds) == 1:
            bump_epoch_elsewhere(world)

    world.sites.hook = conflict_once
    worker = world.worker()
    worker.tick()
    assert worker.status().conflicts == 1
    outbox = world.read("/a")["outbox"]
    assert outbox.build_progress().done == 0  # the cursor did not move
    assert outbox.count_states()["pending"] == 1  # the job is back
    worker.tick()
    assert kinds == [("d001", "upsert"), ("d001", "upsert")]  # merged again
    rows = world.rows("/a", "d000", "d001", "d002")
    assert {row.generation for row in rows.values()} == {generation}
    outbox = world.read("/a")["outbox"]
    assert outbox.build_progress() is None
    assert outbox.count_states()["pending"] == 0


def test_restart_of_a_running_build_writes_all_rows_with_the_new_generation(
    world: World,
) -> None:
    uids = put_docs(world, "/a", 5)
    request_build(world, "/a")
    first = world.read("/a")["outbox"].build_generation()
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=2))
    worker.tick()
    assert world.read("/a")["outbox"].build_progress().done == 2
    request_build(world, "/a", restart=True)
    outbox = world.read("/a")["outbox"]
    second = outbox.build_generation()
    assert second is not None and second > first
    assert outbox.build_cursor() is None  # back at the head
    for _ in range(4):
        worker.tick()
    rows = world.rows("/a", *uids)
    assert set(rows) == set(uids)
    assert {row.generation for row in rows.values()} == {second}
    assert world.read("/a")["outbox"].build_progress() is None


# -- just after taking over an expired lease ------


def leave_lease(world: World, *, released: bool) -> None:
    """Another process held the lease and either released it or died."""
    lease.acquire(world.db, "earlier-process", now=T0 - 120, ttl=60)
    if released:
        lease.release(world.db, "earlier-process")


def security_kind_after(world: World, worker: IndexWorker) -> str:
    world.save("/a", "u1")
    worker.tick()
    with world.edit() as sites:
        sites["/a"]["outbox"].add("u1", "security_update", now=int(world.clock() * 1e6))
    kinds: list[str] = []
    world.sites.hook = lambda work: kinds.append(work.kind)
    worker.tick()
    world.sites.hook = None
    assert len(kinds) == 1
    return kinds[0]


def test_security_update_after_lease_takeover_stays_an_acl_update(
    world: World,
) -> None:
    # No window after a takeover: rows the previous holder left with an
    # older body are used by no search.
    leave_lease(world, released=False)  # expired at T0 - 60
    worker = world.worker()
    assert security_kind_after(world, worker) == "security_update"


def test_backend_is_asked_every_tick(world: World) -> None:
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()
    first = world.backend
    world.backend = FakeBackend()  # the shared backend was replaced
    world.save("/a", "u2")
    worker.tick()
    assert set(world.rows("/a", "u2")) == {"u2"}
    assert world.backend is not first


def test_aborted_flush_keeps_retry_uids(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ZODB.POSException import ConflictError

    put_docs(world, "/a", 3)
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = True
    request_build(world, "/a")
    original = Outbox.add
    failures = [1]

    def add_once_fails(self: Outbox, *args: Any, **kwargs: Any) -> Any:
        if failures:
            failures.pop()
            raise ConflictError("the sweep collides")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Outbox, "add", add_once_fails)
    worker = world.worker()
    worker.tick()  # d001 cannot be read; the sweep's flush collides
    assert not failures
    monkeypatch.setattr(Outbox, "add", original)
    outbox = world.read("/a")["outbox"]
    assert outbox.build_retries_pending()  # not lost with the aborted sweep
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = False
    for _ in range(3):
        worker.tick()
    assert set(world.rows("/a", "d000", "d001", "d002")) == {"d000", "d001", "d002"}
    assert world.read("/a")["outbox"].build_progress() is None


def test_loop_releases_lease_after_the_current_tick(
    world: World,
) -> None:
    import os
    import signal

    from collective.lancedb.indexing.signals import install_sigterm

    world.save("/a", "u1")
    worker = world.worker()
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    seen_at_release: list[int] = []
    original_release = lease.release

    def release(db: Any, owner: str) -> bool:
        # What the lease's release sees: the tick's work already committed.
        seen_at_release.append(world.read("/a")["outbox"].stats().pending)
        return original_release(db, owner)

    def signal_mid_tick(work: Work) -> None:
        world.sites.hook = None
        os.kill(os.getpid(), signal.SIGTERM)  # inside the tick's transaction

    try:
        assert install_sigterm(worker.request_stop)
        world.sites.hook = signal_mid_tick
        import collective.lancedb.indexing.worker as worker_module

        worker_module.lease.release = release  # type: ignore[assignment]
        worker.run()  # returns once the tick that got the signal is done
    finally:
        lease.release = original_release  # type: ignore[assignment]
        signal.signal(signal.SIGTERM, previous)
    assert set(world.rows("/a", "u1")) == {"u1"}
    assert seen_at_release == [0]
    assert worker.stopped.is_set()
    assert lease.read(world.db) is None or lease.read(world.db).owner != (
        worker.writer_id
    )


def test_request_stop_only_sets_the_flag(world: World) -> None:
    worker = world.worker()
    world.save("/a", "u1")
    worker.tick()  # holds the lease
    connections_before = len(world.db.connectionDebugInfo())
    worker.request_stop()
    # Nothing was given back yet: that is the loop's job, after its tick.
    held = lease.read(world.db)
    assert held is not None and held.owner == worker.writer_id
    assert worker.status().holds_lease
    assert not worker.stopped.is_set()
    assert len(world.db.connectionDebugInfo()) == connections_before


# -- one apply per site, the lease and the sweep, table marks ------


class CountingApply(FakeBackend):
    def __init__(self) -> None:
        super().__init__()
        self.applies: list[TableName] = []

    def apply(self, table: TableName, batch: Any) -> Any:
        self.applies.append(table)
        return super().apply(table, batch)


def test_tick_is_one_apply_per_site(world: World) -> None:
    backend = CountingApply()
    world.backend = backend
    put_docs(world, "/a", 5)
    request_build(world, "/a")
    for uid in ("e1", "e2", "e3"):
        world.save("/a", uid)
        world.save("/b", uid)
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=2))
    ticks = 0
    while worker.tick():
        ticks += 1
        # Jobs and the build's page of a site go in one write.
        assert sorted(backend.applies) == sorted(set(backend.applies))
        backend.applies.clear()
    assert ticks >= 4  # several ticks, each with work of both kinds
    assert world.read("/a")["outbox"].build_progress() is None


def test_no_sweep_or_flush_after_lease_lost(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    swept: list[str] = []
    sweep, flush = Outbox.sweep, Outbox.flush_build_retries

    def recording_sweep(self: Outbox, **kwargs: Any) -> Any:
        swept.append("sweep")
        return sweep(self, **kwargs)

    def recording_flush(self: Outbox, **kwargs: Any) -> Any:
        swept.append("flush")
        return flush(self, **kwargs)

    monkeypatch.setattr(Outbox, "sweep", recording_sweep)
    monkeypatch.setattr(Outbox, "flush_build_retries", recording_flush)
    worker = world.worker()
    world.save("/a", "u0")
    worker.tick()  # the table exists
    swept.clear()
    world.save("/a", "u1")
    world.save("/b", "u2")

    def lose_the_lease(work: Work) -> None:
        world.clock.now = T0 + 45  # less than the write margin left
        manager = transaction.TransactionManager()
        connection = world.db.open(transaction_manager=manager)
        connection.root()[lease.LEASE_KEY] = PersistentMapping(
            {"owner": "another-process", "until": T0 + 500, "acquired_at": T0}
        )
        manager.commit()
        connection.close()

    world.sites.hook = lose_the_lease
    worker.tick()
    assert swept == []
    assert not worker.status().holds_lease


def table_marks(world: World) -> list[str]:
    return [c for c in world.sites.calls if c == "table_created:/a"]


def conflict_on(world: World, *uids: str) -> None:
    """The ticks writing these uids conflict once each."""
    left = list(uids)

    def hook(work: Work) -> None:
        if work.uid in left:
            left.remove(work.uid)
            bump_epoch_elsewhere(world)

    world.sites.hook = hook


def test_on_table_created_again_after_an_aborted_tick(world: World) -> None:
    world.save("/a", "u1")
    conflict_on(world, "u1")
    worker = world.worker()
    worker.tick()
    assert worker.status().conflicts == 1
    assert len(table_marks(world)) == 1
    worker.tick()  # the mark of the aborted tick went with it
    assert len(table_marks(world)) == 2
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_on_table_created_is_called_until_its_commit_succeeds(world: World) -> None:
    world.save("/a", "u1")
    world.save("/a", "u2")
    world.sites.calls.clear()
    left = ["first", "second"]

    def hook(work: Work) -> None:
        if left and work.uid == "u1":
            left.pop()
            bump_epoch_elsewhere(world)

    world.sites.hook = hook
    worker = world.worker()
    for _ in range(3):
        worker.tick()
    assert worker.status().conflicts == 2
    assert len(table_marks(world)) == 3


def test_on_table_created_is_called_in_every_writing_tick(world: World) -> None:
    worker = world.worker()
    for uid in ("u1", "u2", "u3"):
        world.save("/a", uid)
        worker.tick()
    assert len(table_marks(world)) == 3


def test_aborted_commit_undoes_finish_and_notifies_again(world: World) -> None:
    uids = put_docs(world, "/a", 3)
    request_build(world, "/a")
    conflict_on(world, uids[-1])  # the tick that reads the last page
    worker = world.worker()
    worker.tick()
    assert worker.status().conflicts == 1
    # Notified inside the aborted transaction: the finish was undone.
    assert build_calls(world) == ["finished"]
    assert world.read("/a")["outbox"].build_progress() is not None
    worker.tick()
    assert build_calls(world) == ["finished", "finished"]
    assert world.read("/a")["outbox"].build_progress() is None
    assert set(world.rows("/a", *uids)) == set(uids)


def test_a_network_directory_is_probed_before_writing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A reader that mounts the directory read-only and was not given the
    # role reader stops here, as on a local disk.
    import dataclasses

    from collective.lancedb import store

    check = store.check_store
    probed: list[Any] = []

    def on_nfs(db: Any, settings: Any) -> Any:
        return dataclasses.replace(check(db, settings), filesystem="nfs4")

    def probe(path: Any) -> bool:
        probed.append(path)
        return False

    monkeypatch.setattr(store, "check_store", on_nfs)
    monkeypatch.setattr(store, "probe_writable", probe)
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    assert probed
    assert worker.status().blocked_reason == "not_writable"
    assert world.rows("/a", "u1") == {}


@pytest.mark.parametrize(("released", "previous"), [(True, "none"), (False, "expired")])
def test_taking_the_lease_is_logged_with_the_previous_holder(
    world: World, caplog: pytest.LogCaptureFixture, released: bool, previous: str
) -> None:
    # A deployment can tell from the log whether the writer it replaced gave
    # the lease back before it stopped.
    import logging

    leave_lease(world, released=released)
    worker = world.worker()
    with caplog.at_level(logging.INFO, logger="collective.lancedb.indexing.worker"):
        worker.tick()
        world.clock.now += WorkerSettings().lease_ttl / 2  # extended, not taken
        worker.tick()
    taken = [
        r.getMessage()
        for r in caplog.records
        if "took the writer lease" in r.getMessage()
    ]
    assert taken == [
        f"this process took the writer lease (previous holder: {previous})"
    ]


def _bind(world: World, store_id: str) -> None:
    manager = transaction.TransactionManager()
    connection = world.db.open(transaction_manager=manager)
    connection.root()[STORE_KEY] = PersistentMapping(
        {"store_id": store_id, "path": str(world.settings.uri)}
    )
    manager.commit()
    connection.close()


def _out_of_range(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from collective.lancedb.compat import classify
    from collective.lancedb.indexing import worker as worker_module

    monkeypatch.setattr(
        worker_module, "check_installed", lambda: classify("9.0.0", "99.0.0")
    )


def _not_writable(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from collective.lancedb import store

    monkeypatch.setattr(store, "probe_writable", lambda path: False)


def _marker_missing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(world, "id-in-zodb")  # recorded, but the directory has no marker


def _marker_without_binding(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from collective.lancedb.store import write_marker

    assert world.settings.uri is not None
    write_marker(world.settings.uri, "id-of-another-zodb")


def _unbound_nonempty(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert world.settings.uri is not None
    (world.settings.uri / "documents__other.lance").mkdir(parents=True)


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (_out_of_range, "pair_out_of_range"),
        (_not_writable, "not_writable"),
        (_marker_missing, "store_marker_missing"),
        (_marker_without_binding, "store_marker_without_binding"),
        (_unbound_nonempty, "store_unbound_nonempty"),
    ],
)
def test_blocked_writer_never_acquires(
    world: World, monkeypatch: pytest.MonkeyPatch, prepare: Any, reason: str
) -> None:
    prepare(world, monkeypatch)
    world.save("/a", "u1")
    worker = world.worker()
    for _ in range(2):
        world.clock.now += 61
        assert not worker.tick()
    assert worker.status().blocked_reason == reason
    assert lease.read(world.db) is None
    assert world.rows("/a", "u1") == {}


# -- the build: retries, notification, generation, failure ----------------------


def _flush_collides(monkeypatch: pytest.MonkeyPatch, until: list[bool]) -> None:
    """The sweep's flush collides while ``until`` holds a value."""
    from ZODB.POSException import ConflictError

    flush = Outbox.flush_build_retries

    def colliding(self: Outbox, **kwargs: Any) -> Any:
        if until:
            raise ConflictError("the sweep collides")
        return flush(self, **kwargs)

    monkeypatch.setattr(Outbox, "flush_build_retries", colliding)


def test_build_does_not_finish_while_retry_uids_remain(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_docs(world, "/a", 3)
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = True
    request_build(world, "/a")
    _flush_collides(monkeypatch, [True])
    worker = world.worker()
    for _ in range(3):
        worker.tick()
    outbox = world.read("/a")["outbox"]
    assert outbox.build_retries_pending()  # d001 is still a retry uid
    assert outbox.build_progress() is not None
    assert build_calls(world) == []


def test_build_finishes_only_after_flush_succeeds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uids = put_docs(world, "/a", 3)
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = True
    request_build(world, "/a")
    colliding = [True]
    _flush_collides(monkeypatch, colliding)
    worker = world.worker()
    worker.tick()
    worker.tick()
    assert build_calls(world) == []
    colliding.clear()  # the flush goes through now
    with world.edit() as sites:
        sites["/a"]["docs"]["d001"]["broken"] = False
    for _ in range(3):
        worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None
    assert build_calls(world) == ["finished"]
    assert set(world.rows("/a", *uids)) == set(uids)


def test_flush_adds_jobs_and_clears_retry_uids_in_one_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ZODB.POSException import ConflictError

    put_docs(world, "/a", 3)
    with world.edit() as sites:
        for uid in ("d000", "d002"):
            sites["/a"]["docs"][uid]["broken"] = True
    request_build(world, "/a")
    add = Outbox.add
    added: list[str] = []

    def second_add_fails(self: Outbox, uid: str, *args: Any, **kwargs: Any) -> Any:
        added.append(uid)
        if len(added) == 2:
            raise ConflictError("the sweep collides after its first job")
        return add(self, uid, *args, **kwargs)

    monkeypatch.setattr(Outbox, "add", second_add_fails)
    world.worker().tick()
    assert len(added) == 2  # the flush got halfway
    outbox = world.read("/a")["outbox"]
    # Neither the job it added nor the uids it cleared were kept.
    assert outbox.count_states()["pending"] == 0
    assert outbox.build_retries_pending()


def test_build_finished_is_notified_inside_the_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_docs(world, "/a", 2)
    request_build(world, "/a")
    seen: list[tuple[bool, bool]] = []

    def finished(self: Session) -> None:
        # The finish is not committed yet: the same transaction carries it.
        seen.append(
            (self.outbox.build_progress() is None, bool(self.outbox._p_changed))
        )
        self.calls.append("finished")

    monkeypatch.setattr(Session, "on_build_finished", finished)
    world.worker().tick()
    assert seen == [(True, True)]
    assert world.read("/a")["outbox"].build_progress() is None


def test_build_requested_in_the_session_transaction_starts_on_the_next_tick(
    world: World,
) -> None:
    from collective.lancedb.generation import tid_to_generation

    uids = put_docs(world, "/a", 3)
    world.save("/a", "zz-edit")  # the tick commits a write

    def start(session: Any, now_us: int) -> None:
        if session.site_id == "/a":
            session.outbox.request_build(now=now_us)
            # Name the tick's transaction, to find it in the storage.
            session.outbox._p_jar.transaction_manager.get().note("requesting")
            world.sites.begin = None

    world.sites.begin = start
    worker = world.worker()
    worker.tick()
    (requesting,) = [
        tid_to_generation(txn.tid)
        for txn in world.db.storage.iterator()
        if txn.description == b"requesting"
    ]
    assert world.read("/a")["outbox"].build_generation() == requesting
    worker.tick()
    rows = world.rows("/a", *uids)
    assert {row.generation for row in rows.values()} == {requesting}


def test_cursor_finishes_with_overlapping_jobs(world: World) -> None:
    uids = put_docs(world, "/a", 6)
    request_build(world, "/a")
    for uid in ("d001", "d004"):
        world.save("/a", uid, title=f"Edited {uid}")
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=2))
    for _ in range(8):
        worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None
    assert build_calls(world) == ["finished"]
    assert world.read("/a")["outbox"].count_states()["pending"] == 0
    assert set(world.rows("/a", *uids)) == set(uids)
    by_uid = Predicate(
        site_id="/a", acl=UNRESTRICTED, dates=ANY_TIME, uids=("d001", "d004")
    )
    texts = world.backend.fetch_texts(
        documents_table_name("/a"), by_uid, current=ANY_ROW
    )
    assert {uid: text.title for uid, text in texts.items()} == {
        "d001": "Edited d001",
        "d004": "Edited d004",
    }


def test_cursor_write_clears_dead_by_uid(world: World) -> None:
    put_docs(world, "/a", 2)
    with world.edit() as sites:
        outbox = sites["/a"]["outbox"]
        outbox.add("d001", "upsert", now=0)
    with world.edit() as sites:
        outbox = sites["/a"]["outbox"]
        (work,) = outbox.claim(10, now=10**18)
        outbox.retry(work, now=10**18, error="ValueError", max_attempts=1)
    assert "d001" in world.read("/a")["outbox"].dead_by_uid
    request_build(world, "/a")
    worker = world.worker()
    for _ in range(3):
        worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None
    assert "d001" not in world.read("/a")["outbox"].dead_by_uid


def test_failed_build_does_not_advance_until_restart(world: World) -> None:
    put_docs(world, "/a", 3)
    request_build(world, "/a")
    world.sites.uid_index = False
    worker = world.worker()
    worker.tick()
    world.sites.uid_index = True  # readable again, but the build failed
    for _ in range(3):
        worker.tick()
    progress = world.read("/a")["outbox"].build_progress()
    assert progress is not None and progress.error == "uid_index_missing"
    assert progress.done == 0
    assert world.rows("/a", "d000") == {}
    request_build(world, "/a")
    for _ in range(3):
        worker.tick()
    assert world.read("/a")["outbox"].build_progress() is None


def test_request_build_after_failure_starts_over(world: World) -> None:
    put_docs(world, "/a", 4)
    request_build(world, "/a")
    worker = world.worker(worker_settings=WorkerSettings(batch_limit=2))
    worker.tick()
    first = world.read("/a")["outbox"]
    assert first.build_cursor() is not None  # half way
    generation = first.build_generation()
    with world.edit() as sites:
        sites["/a"]["outbox"].fail_build("uid_index_missing")
    assert request_build(world, "/a")
    outbox = world.read("/a")["outbox"]
    assert outbox.build_cursor() is None  # from the first uid again
    assert outbox.build_progress().done == 0
    assert outbox.build_generation() != generation


def test_merged_uid_generation_is_the_larger(world: World) -> None:
    put_docs(world, "/a", 2)
    request_build(world, "/a")
    build = world.read("/a")["outbox"].build_generation()
    world.save("/a", "d001", title="Edited")  # a job newer than the build
    job = world.read("/a")["outbox"].claim(10, now=10**18)[0].generation
    assert job > build
    world.worker().tick()
    rows = world.rows("/a", "d000", "d001")
    assert rows["d001"].generation == job
    assert rows["d000"].generation == build


def test_progress_is_none_when_not_building() -> None:
    outbox = Outbox()
    assert outbox.build_progress() is None
    assert outbox.build_generation() is None


def test_unverified_pair_in_range_only_warns(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.compat import VERIFIED_PAIRS
    from collective.lancedb.compat import classify
    from collective.lancedb.indexing import worker as worker_module

    lancedb, pylance = VERIFIED_PAIRS[-1]
    unverified = classify(lancedb.rsplit(".", 1)[0] + ".99", pylance)
    assert unverified.status == "unverified"
    monkeypatch.setattr(worker_module, "check_installed", lambda: unverified)
    world.save("/a", "u1")
    worker = world.worker()
    worker.tick()
    # Shown on the status page, but the process stays the writer.
    assert worker.status().compat.status == "unverified"
    assert worker.status().blocked_reason is None
    assert set(world.rows("/a", "u1")) == {"u1"}


def test_unreadable_table_blocks_only_that_site(world: World) -> None:
    world.save("/a", "u1")
    world.save("/b", "u2")
    first = world.worker()
    first.tick()
    first.stop()
    world.backend.drop_table(documents_table_name("/a"))
    world.save("/a", "u3")
    world.save("/b", "u4")
    second = world.worker()
    second.tick()
    assert second.status().site_blocked == {"/a": "table_damaged"}
    assert set(world.rows("/b", "u4")) == {"u4"}  # the other site goes on
    assert not world.backend.table_exists(documents_table_name("/a"))


def test_takeover_of_expired_schedules_one_scan_and_no_requeue(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans: list[str] = []
    find = world.backend.find_duplicate_uids

    def counting(table: TableName, *, limit: int) -> Any:
        scans.append(table)
        return find(table, limit=limit)

    monkeypatch.setattr(world.backend, "find_duplicate_uids", counting)
    world.save("/a", "u1")
    holder = world.worker()
    holder.tick()  # holds the lease and never gives it back
    pending = world.read("/a")["outbox"].count_states()["pending"]
    world.clock.now += WorkerSettings().lease_ttl + 1  # expired
    second = world.worker()
    for _ in range(6):
        world.clock.now += WorkerSettings().lease_ttl
        second.tick()
    # One scan per site with a table, once the window passed; nothing
    # requeued without duplicates.
    assert scans == [documents_table_name("/a")]
    assert world.read("/a")["outbox"].count_states()["pending"] == pending


def test_a_write_overtaken_by_a_newer_one_completes_its_job(world: World) -> None:
    # Another writer stored a newer generation between this tick's read and
    # its write: the item is skipped, the job is done (the
    # newer writer's job covers the document) and Status counts it.
    import dataclasses

    from collective.lancedb.backend.records import BatchResult
    from collective.lancedb.backend.records import Outcome

    world.save("/a", "u1")
    real_apply = world.backend.apply

    def overtaken(table: Any, batch: Any) -> BatchResult:
        result = real_apply(table, batch)
        return dataclasses.replace(
            result,
            outcomes={uid: Outcome.SKIPPED_STALE for uid in result.outcomes},
            rows_written=0,
        )

    world.backend.apply = overtaken  # type: ignore[method-assign]
    worker = world.worker()
    worker.tick()
    assert world.read("/a")["outbox"].stats().pending == 0
    assert worker.status().skipped_stale == 1
