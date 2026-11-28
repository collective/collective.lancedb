"""The process-wide backend (backend.shared) with a real LanceDB directory."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend import shared
from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import ForkedAfterOpen
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/sites/My-Site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 4, 11, tzinfo=UTC)
ALL = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME)


def records(prefix: str, count: int, generation: int = 1) -> tuple[DocumentRecord, ...]:
    return tuple(
        DocumentRecord(
            SITE,
            f"{prefix}{n:05d}",
            f"{generation:016x}",
            "T",
            None,
            "B",
            FilterColumns(("a",), None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        for n in range(count)
    )


@pytest.fixture
def root() -> dict[str, Any]:
    return {}


@pytest.fixture
def writer(tmp_path: Path, root: dict[str, Any]) -> Iterator[Any]:
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    shared.reset_backend()
    with use_settings(settings):
        backend = shared.get_backend(root)
        backend.ensure_table(TABLE)
        backend.apply(TABLE, WriteBatch(upserts=records("base", 2000), indexed_at=NOW))
        yield backend
    shared.reset_backend()


def test_same_object_across_threads(writer: Any, root: dict[str, Any]) -> None:
    seen: list[Any] = []

    def get() -> None:
        seen.append(shared.get_backend(root))

    threads = [threading.Thread(target=get) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(backend is writer for backend in seen)
    assert shared.peek_backend() is writer


def test_concurrent_searches_while_writing(writer: Any) -> None:
    expected = {f"base{n:05d}" for n in range(2000)}
    base_only = Predicate(
        site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME, uids=tuple(sorted(expected))
    )
    errors: list[str] = []

    def write() -> None:
        for round_ in range(20):
            writer.apply(
                TABLE,
                WriteBatch(upserts=records(f"w{round_:02d}-", 50), indexed_at=NOW),
            )

    def search() -> None:
        for _ in range(100):
            try:
                page = writer.list_uids(TABLE, base_only, limit=5000)
                if set(page.uids) != expected:
                    errors.append("mismatch")
            except Exception as exc:
                errors.append(type(exc).__name__)

    threads = [threading.Thread(target=write)] + [
        threading.Thread(target=search) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def test_one_call_reads_one_version_while_writing(writer: Any) -> None:
    stop = threading.Event()

    def write() -> None:
        round_ = 0
        while not stop.is_set():
            writer.apply(
                TABLE,
                WriteBatch(upserts=records(f"v{round_:03d}-", 20), indexed_at=NOW),
            )
            round_ += 1

    def one_call(handle: Any) -> tuple[int, int]:
        # Several reads inside one call, as a full-text search makes.
        first = int(handle.version)
        handle.search().where("uid = 'base00001'").limit(1).to_list()
        handle.count_rows()
        return first, int(handle.version)

    thread = threading.Thread(target=write)
    thread.start()
    try:
        for _ in range(200):
            before, after = writer._read(TABLE, one_call)
            assert before == after
    finally:
        stop.set()
        thread.join()


def test_maintain_refreshes_the_cached_handle(writer: Any) -> None:
    assert writer.unindexed_rows(TABLE) > 0
    report = writer.maintain(TABLE, MaintenancePolicy(retention_seconds=900))
    assert writer.version(TABLE) == report.version_after
    assert writer.unindexed_rows(TABLE) == 0


def test_role_none_raises_backend_disabled(tmp_path: Path) -> None:
    shared.reset_backend()
    settings = Settings(role=Role.NONE, uri=tmp_path / "db", client_home=tmp_path)
    with use_settings(settings), pytest.raises(BackendDisabled):
        shared.get_backend({})


def test_reader_gets_a_read_only_backend(writer: Any, tmp_path: Path) -> None:
    shared.reset_backend()
    settings = Settings(role=Role.READER, uri=tmp_path / "db", client_home=tmp_path)
    with use_settings(settings):
        reader = shared.get_backend({})
        assert reader.read_only
        assert reader.count_rows(TABLE) == 2000


def test_backend_follows_a_binding_made_after_first_open(tmp_path: Path) -> None:
    from collective.lancedb.store import STORE_KEY
    from collective.lancedb.store import write_marker

    shared.reset_backend()
    root: dict[str, Any] = {}
    settings = Settings(role=Role.WRITER, uri=None, client_home=tmp_path / "home")
    with use_settings(settings):
        first = shared.get_backend(root)
        assert first.uri == tmp_path / "home" / "lancedb"  # type: ignore[attr-defined]
        assert shared.get_backend(root) is first  # nothing changed: kept
        bound = tmp_path / "bound"
        write_marker(bound, "id-1")
        root[STORE_KEY] = {"store_id": "id-1", "path": str(bound)}
        second = shared.get_backend(root)
        assert second is not first
        assert second.uri == bound  # type: ignore[attr-defined]
        assert shared.get_backend(root) is second
    shared.reset_backend()


# -- fork ---------------------------------------------------------------------------


def _in_child(body: Any, timeout: float = 10.0) -> dict[str, Any]:
    """Run ``body()`` in a forked child; return what it reported."""
    reader, writer_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.close(reader)
        try:
            result = body()
        except BaseException as exc:
            result = {"error": type(exc).__name__}
        os.write(writer_fd, json.dumps(result).encode())
        os._exit(0)
    os.close(writer_fd)
    started = time.monotonic()
    finished = False
    while time.monotonic() - started < timeout:
        done, _status = os.waitpid(pid, os.WNOHANG)
        if done:
            finished = True
            break
        time.sleep(0.02)
    if not finished:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    report = json.loads(os.read(reader, 65536) or b"{}")
    os.close(reader)
    report["finished"] = finished
    return report


def test_child_after_fork_gets_forked_after_open_and_does_not_hang(
    writer: Any, root: dict[str, Any]
) -> None:
    writer.list_uids(TABLE, ALL, limit=1)

    def body() -> dict[str, Any]:
        refused = 0
        for _ in range(100):
            try:
                shared.get_backend(root)
            except ForkedAfterOpen:
                refused += 1
        return {"refused": refused}

    report = _in_child(body)
    assert report == {"refused": 100, "finished": True}
    assert len(writer.list_uids(TABLE, ALL, limit=5000).uids) == 2000


class _Trap:
    """Stands in for an inherited object; any use is recorded."""

    def __init__(self, name: str, touched: list[str]) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_touched", touched)

    def __getattr__(self, attribute: str) -> Any:
        self._touched.append(f"{self._name}.{attribute}")
        raise AssertionError(f"{self._name}.{attribute} was used in the child")


def test_child_after_fork_never_calls_lancedb(
    writer: Any, root: dict[str, Any]
) -> None:
    writer.list_uids(TABLE, ALL, limit=1)  # the parent has a connection and handles

    def body() -> dict[str, Any]:
        import lancedb

        touched: list[str] = []

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            touched.append("lancedb.connect")
            raise AssertionError("lancedb.connect was called in the child")

        lancedb.connect = forbidden
        inherited = shared._backend
        # Everything the child inherited from the parent's backend.
        inherited.close = lambda: touched.append("backend.close")
        inherited._connection = _Trap("connection", touched)
        for name in list(inherited._handles):
            inherited._handles[name] = _Trap("read handle", touched)
        for name in list(inherited._writers):
            inherited._writers[name] = _Trap("write handle", touched)
        outcomes = []
        for _ in range(3):
            try:
                shared.get_backend(root)
                outcomes.append("opened")
            except ForkedAfterOpen:
                outcomes.append("refused")
        peeked = shared.peek_backend()
        shared.reset_backend()
        return {"outcomes": outcomes, "peek": peeked is None, "touched": touched}

    assert _in_child(body) == {
        "outcomes": ["refused", "refused", "refused"],
        "peek": True,
        "touched": [],
        "finished": True,
    }


def test_guard_checks_pid_before_taking_the_lock(
    writer: Any, root: dict[str, Any]
) -> None:
    with shared._lock:  # held by the parent across the fork

        def body() -> dict[str, Any]:
            try:
                shared.get_backend(root)
            except ForkedAfterOpen:
                return {"refused": True}
            return {"refused": False}

        report = _in_child(body, timeout=5.0)
    assert report == {"refused": True, "finished": True}


def test_rejected_child_is_rejected_again(writer: Any, root: dict[str, Any]) -> None:
    def body() -> dict[str, Any]:
        outcomes = []
        for _ in range(2):
            try:
                shared.get_backend(root)
                outcomes.append("opened")
            except ForkedAfterOpen:
                outcomes.append("refused")
        shared.reset_backend()  # does nothing in the child
        try:
            shared.get_backend(root)
            outcomes.append("opened")
        except ForkedAfterOpen:
            outcomes.append("refused")
        return {"outcomes": outcomes}

    assert _in_child(body)["outcomes"] == ["refused", "refused", "refused"]


_FORK_BEFORE_OPEN = """
import json, os, sys, time
from datetime import UTC, datetime
from pathlib import Path
from collective.lancedb.backend import shared
from collective.lancedb.backend.records import DocumentRecord, FilterColumns, WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.config import Role, Settings, use_settings

directory = Path(sys.argv[1])
table = documents_table_name("/sites/My-Site")
settings = Settings(role=Role.WRITER, uri=directory / "db", client_home=directory)
with use_settings(settings):
    reader, writer = os.pipe()
    pid = os.fork()  # nothing has opened LanceDB in this process
    if pid == 0:
        os.close(reader)
        backend = shared.get_backend({})
        backend.ensure_table(table)
        record = DocumentRecord(
            "/sites/My-Site", "c1", "0" * 15 + "1", "T", None, "B",
            FilterColumns(("a",), None, None),
            body_version=1, body_contract=1)
        batch = WriteBatch(upserts=(record,), indexed_at=datetime.now(UTC))
        backend.apply(table, batch)
        os.write(writer, json.dumps({"rows": backend.count_rows(table)}).encode())
        os._exit(0)
    os.close(writer)
    os.waitpid(pid, 0)
    print(os.read(reader, 4096).decode())
    print(json.dumps({"parent_forked_after_open": shared.forked_after_open()}))
"""


def test_process_forked_before_open_opens_its_own_backend(tmp_path: Path) -> None:
    import subprocess
    import sys

    # A fresh interpreter: this test process has used LanceDB already, and a
    # fork after that is the case the guard refuses.
    done = subprocess.run(
        [sys.executable, "-c", _FORK_BEFORE_OPEN, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    lines = [
        json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")
    ]
    assert lines == [{"rows": 1}, {"parent_forked_after_open": False}]
