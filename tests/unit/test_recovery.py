"""Checks when the lease is taken: lost versions, damaged tables, takeovers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.indexing.worker import WorkerSettings

pytest.importorskip("ZODB")

# The synthetic sites of the worker tests.
from tests.unit.test_worker import Clock
from tests.unit.test_worker import Sites

T0 = 1_800_000_000.0
TABLE = documents_table_name("/a")


@pytest.fixture
def setup(file_db: Any, tmp_path: Path) -> dict[str, Any]:
    from collective.lancedb.indexing.outbox import Outbox
    from collective.lancedb.indexing.state import WriterState

    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    connection.root()["sites"] = PersistentMapping(
        {
            "/a": PersistentMapping(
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
    return {
        "db": file_db,
        "backend": FakeBackend(),
        "sites": Sites(),
        "clock": Clock(),
        "settings": Settings(
            role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path
        ),
    }


def worker(setup: dict[str, Any]) -> IndexWorker:
    return IndexWorker(
        setup["db"],
        setup["sites"],
        setup["settings"],
        backend_for=lambda root: setup["backend"],
        clock=setup["clock"],
        worker_settings=WorkerSettings(),
    )


def edit(setup: dict[str, Any], uid: str, kind: str = "upsert") -> None:
    manager = transaction.TransactionManager()
    connection = setup["db"].open(transaction_manager=manager)
    site = connection.root()["sites"]["/a"]
    site["docs"][uid] = PersistentMapping({"title": uid, "acl": ["a"]})
    site["outbox"].add(uid, kind, now=int(setup["clock"]() * 1e6))
    manager.commit()
    connection.close()


def site(setup: dict[str, Any]) -> Any:
    return setup["db"].open().root()["sites"]["/a"]


def written(setup: dict[str, Any]) -> IndexWorker:
    first = worker(setup)
    edit(setup, "u1")
    edit(setup, "u2")
    first.tick()
    first.stop()  # gives the lease back
    return first


def test_lost_versions_rebuild_and_bump_the_epoch(setup: dict[str, Any]) -> None:
    written(setup)
    published = site(setup)["state"].published().version
    setup["backend"]._tables[TABLE].version = published - 1  # the disk lost one
    second = worker(setup)
    second.tick()  # recovery starts a restart build; the tick runs it
    state = site(setup)
    assert state["state"].epoch == 1
    assert second.status().rows_written == 2  # both documents written again
    assert state["outbox"].build_progress() is None  # the small build ended
    assert second.status().site_blocked == {}


def test_released_lease_only_compares_versions(setup: dict[str, Any]) -> None:
    written(setup)
    second = worker(setup)
    second.tick()
    state = site(setup)
    assert state["outbox"].build_progress() is None
    assert state["state"].epoch == 0
    assert state["state"].takeover_at() is None


def test_missing_table_blocks_writes_to_it(setup: dict[str, Any]) -> None:
    written(setup)
    setup["backend"].drop_table(TABLE)
    second = worker(setup)
    edit(setup, "u3")
    second.tick()
    assert second.status().site_blocked == {"/a": "table_damaged"}
    assert not setup["backend"].table_exists(TABLE)  # not created again
    assert site(setup)["outbox"].count_states()["pending"] == 1


def test_takeover_of_an_expired_lease(setup: dict[str, Any]) -> None:
    first = worker(setup)
    edit(setup, "u1")
    first.tick()  # holds the lease without giving it back
    setup["clock"].now = T0 + 120
    second = worker(setup)
    edit(setup, "u1", "security_update")
    claimed = []
    setup["sites"].hook = lambda work: claimed.append(work.kind)
    second.tick()
    assert site(setup)["state"].takeover_at() == T0 + 120
    # An ACL change stays one: rows the previous holder left with an older
    # body are used by no search (spec 11, R0; W3 removed).
    assert claimed == ["security_update"]
    assert site(setup)["outbox"].build_progress() is None  # no rebuild


def test_duplicates_are_found_after_a_takeover_and_written_again(
    setup: dict[str, Any],
) -> None:
    from tests.unit.test_worker import Session  # noqa: F401

    first = worker(setup)
    edit(setup, "u1")
    first.tick()
    setup["clock"].now = T0 + 120
    second = worker(setup)
    second.tick()  # takes over the expired lease
    rows = setup["backend"]._tables[TABLE].rows
    copy = dict(rows[0])
    copy["generation"] = "0" * 15 + "1"
    setup["backend"]._add_raw_row(TABLE, copy)
    assert setup["backend"].find_duplicate_uids(TABLE, limit=10).uids == ("u1",)
    setup["clock"].now = T0 + 120 + 121  # past twice the lease's TTL
    second.tick()  # the scan requeues u1
    assert second.status().last_duplicate_scan.duplicated == ("u1",)
    second.tick()  # the write repairs it
    assert setup["backend"].find_duplicate_uids(TABLE, limit=10).uids == ()
    assert lease.read(setup["db"]).owner == second.writer_id


def test_no_write_to_site_until_recovery_commits(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.indexing import recovery

    first = worker(setup)
    edit(setup, "u1")
    first.tick()  # holds the lease without giving it back
    setup["clock"].now = T0 + 120
    edit(setup, "u2")
    checks = recovery.on_acquire
    conflicts = [1]

    def colliding(session: Any, *args: Any, **kwargs: Any) -> Any:
        report = checks(session, *args, **kwargs)
        if conflicts:
            conflicts.pop()
            # Another transaction changes what the checks wrote.
            manager = transaction.TransactionManager()
            connection = setup["db"].open(transaction_manager=manager)
            connection.root()["sites"]["/a"]["state"].bump_epoch()
            manager.commit()
            connection.close()
        return report

    monkeypatch.setattr(recovery, "on_acquire", colliding)
    second = worker(setup)
    second.tick()
    assert second.status().conflicts == 1
    assert "u2" not in setup["backend"].row_states(TABLE, ["u2"])
    assert site(setup)["outbox"].count_states()["pending"] == 1
    second.tick()  # the checks commit, then the site is written
    assert "u2" in setup["backend"].row_states(TABLE, ["u2"])
    assert site(setup)["state"].takeover_at() == T0 + 120


def test_published_version_of_another_table_is_not_compared(
    setup: dict[str, Any],
) -> None:
    written(setup)
    manager = transaction.TransactionManager()
    connection = setup["db"].open(transaction_manager=manager)
    # Published for another table, far ahead of this table's version.
    other = documents_table_name("/elsewhere")
    connection.root()["sites"]["/a"]["state"].publish(other, 99, now=T0)
    manager.commit()
    connection.close()
    second = worker(setup)
    second.tick()
    state = site(setup)
    assert state["state"].epoch == 0
    assert state["outbox"].build_progress() is None
    assert second.status().site_blocked == {}


def test_table_damaged_clears_when_build_on_a_new_table_finishes(
    setup: dict[str, Any],
) -> None:
    written(setup)
    setup["backend"].drop_table(TABLE)
    second = worker(setup)
    second.tick()
    assert second.status().site_blocked == {"/a": "table_damaged"}
    new = documents_table_name("/a", seq=2)
    manager = transaction.TransactionManager()
    connection = setup["db"].open(transaction_manager=manager)
    site_map = connection.root()["sites"]["/a"]
    site_map["table"] = new  # build_restart moved the site to a new table
    site_map["outbox"].request_build(now=int(setup["clock"]() * 1e6), restart=True)
    manager.commit()
    connection.close()
    for _ in range(3):
        second.tick()
    assert site(setup)["outbox"].build_progress() is None
    assert second.status().site_blocked == {}
    assert set(setup["backend"].row_states(new, ["u1", "u2"])) == {"u1", "u2"}
    assert not setup["backend"].table_exists(TABLE)  # the damaged one left alone
