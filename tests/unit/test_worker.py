"""The worker's core without Plone: FileStorage, the fake backend and a
synthetic site source whose documents live in the ZODB root."""

from __future__ import annotations

import errno
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.interfaces import TableName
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
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings
from collective.lancedb.store import STORE_KEY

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
            self.site_id, work.uid, work.generation, doc["title"], None, "B", filters
        )

    def on_table_created(self) -> None:
        return None


class Sites:
    def __init__(self) -> None:
        self.hook: Callable[[Work], None] | None = None
        self.fail: set[str] = set()

    def site_ids(self, connection: Any) -> list[str]:
        return sorted(connection.root()["sites"])

    @contextmanager
    def open(self, connection: Any, site_id: str) -> Iterator[Session]:
        if site_id in self.fail:
            raise RuntimeError("this site cannot be opened")
        site = connection.root()["sites"][site_id]
        yield Session(
            site_id,
            documents_table_name(site_id),
            site["outbox"],
            site["state"],
            site["docs"],
            self.hook,
        )


@dataclass
class World:
    db: Any
    backend: FakeBackend
    sites: Sites
    clock: Clock
    settings: Settings

    def worker(self, **kwargs: Any) -> IndexWorker:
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


def test_network_filesystem_blocks_writer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb import store

    monkeypatch.setattr(store, "filesystem_type", lambda path, **kw: "nfs4")
    world.save("/a", "u1")
    worker = world.worker()
    assert not worker.tick()
    assert worker.status().blocked_reason == "network_filesystem"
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
