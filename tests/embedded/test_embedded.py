"""Behaviour of the real backend that the contract tests cannot show."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest
from tests.versions import ANY_ROW
from tests.versions import TEST_VERSION

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.embedded import is_file_vanished
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/sites/My-Site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 4, 11, tzinfo=UTC)


def record(uid: str, generation: int, title: str = "T") -> DocumentRecord:
    return DocumentRecord(
        SITE,
        uid,
        f"{generation:016x}",
        title,
        None,
        "B",
        FilterColumns(("a",), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def write(backend: EmbeddedBackend, *records: DocumentRecord) -> Any:
    return backend.apply(TABLE, WriteBatch(upserts=records, indexed_at=NOW))


@pytest.fixture
def uri(tmp_path: Path) -> Path:
    return tmp_path / "lancedb"


@pytest.fixture
def backend(uri: Path) -> Any:
    backend = EmbeddedBackend(uri)
    backend.ensure_table(TABLE)
    yield backend
    backend.close()


def test_handle_is_refreshed_before_write(backend: EmbeddedBackend, uri: Path) -> None:
    write(backend, record("u0", 1))  # the cached handle is now open
    other = EmbeddedBackend(uri)  # another process
    write(other, record("u1", 5, "Newer"))
    result = write(backend, record("u1", 4, "Older"))
    assert result.outcomes == {"u1": Outcome.SKIPPED_STALE}
    backend.refresh(TABLE)
    assert backend.row_states(TABLE, ["u1"])["u1"].copies == 1
    by_uid = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME, uids=("u1",))
    assert backend.fetch_texts(TABLE, by_uid, current=ANY_ROW)["u1"].title == "Newer"


def test_reads_keep_the_open_version_until_refresh(
    backend: EmbeddedBackend, uri: Path
) -> None:
    write(backend, record("u0", 1))
    EmbeddedBackend(uri).apply(
        TABLE, WriteBatch(upserts=(record("u1", 1),), indexed_at=NOW)
    )
    assert "u1" not in backend.row_states(TABLE, ["u1"])
    backend.refresh(TABLE)
    assert "u1" in backend.row_states(TABLE, ["u1"])


def _vanish_open_version(uri: Path) -> None:
    """Make the files of every older version disappear, as a cleanup in
    another process does."""
    table = lancedb.connect(str(uri)).open_table(TABLE)
    for number in range(20):
        row = document_row(record(f"w{number}", 1), NOW)
        table.add(pa.Table.from_pylist([row], schema=table_schema()))
    dataset = table.to_lance()
    dataset.optimize.compact_files(defer_index_remap=False)
    table.checkout_latest()
    from datetime import timedelta

    table.to_lance().cleanup_old_versions(
        older_than=timedelta(0), delete_unverified=True
    )


def test_vanished_version_is_retried_once(backend: EmbeddedBackend, uri: Path) -> None:
    write(backend, record("u0", 1))
    for number in range(5):
        write(backend, record(f"u{number + 1}", 1))
    version = backend.version(TABLE)
    _vanish_open_version(uri)
    predicate = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME)
    page = backend.list_uids(TABLE, predicate, limit=100)
    assert {f"u{n}" for n in range(6)} <= set(page.uids)
    assert backend.version(TABLE) > version


class _AlwaysVanished:
    """A table handle whose files are always gone."""

    version = 3
    refreshed = 0

    def search(self) -> Any:
        raise OSError("LanceError(IO): No such file or directory (os error 2)")

    def checkout_latest(self) -> None:
        self.refreshed += 1


def test_second_failure_raises_backend_read_error(
    backend: EmbeddedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[_AlwaysVanished] = []

    def open_vanished(table: Any) -> _AlwaysVanished:
        opened.append(_AlwaysVanished())
        return opened[-1]

    backend._handles[TABLE] = _AlwaysVanished()
    monkeypatch.setattr(backend, "_open", open_vanished)
    with pytest.raises(BackendReadError):
        backend.row_states(TABLE, ["u1"])
    assert len(opened) == 1  # one retry, on a newly opened handle


def test_errors_do_not_carry_row_values(
    backend: EmbeddedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "uid-secret-1234"
    write(backend, record("u0", 1))
    handle = backend._writers[TABLE]

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"cannot merge {secret} with group:secret")

    monkeypatch.setattr(handle, "merge_insert", fail)
    with pytest.raises(BackendError) as info:
        write(backend, record(secret, 1))
    assert secret not in str(info.value)
    assert "group:secret" not in str(info.value)
    assert isinstance(info.value.__cause__, RuntimeError)


def test_is_file_vanished() -> None:
    # The form observed when the files of an open version were cleaned up
    # (the shared-backend spike, B6), with the path cut out.
    assert is_file_vanished(RuntimeError("lance error: Not found: /x/data/a.lance"))
    assert is_file_vanished(
        RuntimeError("lance error: LanceError(IO): Generic N/A error: Not found: /x")
    )
    assert is_file_vanished(OSError("No such file or directory (os error 2)"))
    assert is_file_vanished(OSError("Stale file handle (os error 116)"))
    assert not is_file_vanished(RuntimeError("Retryable commit conflict"))
    assert not is_file_vanished(ValueError("Table 'documents' was not found"))
    assert not is_file_vanished(RuntimeError("Schema error: column not found: body"))
    assert not is_file_vanished(KeyError("not found"))


def test_list_tables_reads_every_page(backend: EmbeddedBackend) -> None:
    names = [documents_table_name(f"/sites/s{n:02d}") for n in range(13)]
    for name in names:
        backend.ensure_table(name)
    assert backend.list_tables() == sorted([TABLE, *names])


def test_readonly_does_not_create_the_directory(tmp_path: Path) -> None:
    from collective.lancedb.backend.errors import BackendUnavailable
    from collective.lancedb.backend.readonly import ReadOnlyBackend

    missing = tmp_path / "not-mounted"
    reader = ReadOnlyBackend(missing)
    with pytest.raises(BackendUnavailable):
        reader.count_rows(TABLE)
    with pytest.raises(BackendUnavailable):
        reader.list_tables()
    assert not missing.exists()


def test_readonly_proxy_rejects_names_outside_the_allowlist(
    backend: EmbeddedBackend, uri: Path
) -> None:
    from collective.lancedb.backend.errors import ReadOnlyError
    from collective.lancedb.backend.readonly import ReadOnlyBackend

    write(backend, record("u1", 1))
    reader = ReadOnlyBackend(uri)
    reader.count_rows(TABLE)
    handle = reader._handles[TABLE]
    for name in ("add", "merge_insert", "delete", "update", "optimize", "to_lance"):
        with pytest.raises(ReadOnlyError):
            getattr(handle, name)
    with pytest.raises(ReadOnlyError):
        handle.version = 1
    connection = reader._connect()
    for name in ("create_table", "drop_table", "drop_all_tables", "rename_table"):
        with pytest.raises(ReadOnlyError):
            getattr(connection, name)


def test_search_builders_used_by_reads_have_no_write_names(
    backend: EmbeddedBackend,
) -> None:
    write(backend, record("u1", 1))
    builder = backend._handles[TABLE].search().where("true").select(["uid"]).limit(1)
    for name in ("add", "merge_insert", "delete", "update", "optimize", "to_lance"):
        assert not hasattr(builder, name), name


def test_writer_that_never_wrote_does_not_create_the_directory(
    tmp_path: Path,
) -> None:
    from collective.lancedb.backend.errors import BackendUnavailable

    missing = tmp_path / "never-written"
    backend = EmbeddedBackend(missing)
    for read in (lambda: backend.count_rows(TABLE), backend.list_tables):
        with pytest.raises(BackendUnavailable):
            read()
    assert not missing.exists()
    backend.ensure_table(TABLE)
    assert missing.is_dir()


def test_table_exists_is_free_when_handle_is_open(
    backend: EmbeddedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(backend, record("u1", 1))

    def no_io(name: str) -> Any:
        raise AssertionError("table_exists opened the table")

    monkeypatch.setattr(backend, "_open", no_io)
    assert backend.table_exists(TABLE)


def test_refresh_swaps_the_read_handle_and_old_one_is_released(
    backend: EmbeddedBackend,
) -> None:
    import gc
    import weakref

    write(backend, record("u1", 1))
    old = weakref.ref(backend._handles[TABLE])
    pinned = backend._handles[TABLE]
    version = int(pinned.version)
    write(backend, record("u2", 1))
    assert backend._handles[TABLE] is not pinned
    assert int(pinned.version) == version  # a read in progress keeps its version
    assert backend.version(TABLE) > version
    del pinned
    gc.collect()
    assert old() is None


def test_write_handle_is_not_the_read_handle(backend: EmbeddedBackend) -> None:
    write(backend, record("u1", 1))
    assert backend._writers[TABLE] is not backend._handles[TABLE]


def test_read_records_without_body_selects_no_text_column(tmp_path: Path) -> None:
    from collective.lancedb.backend.rows import TEXT_COLUMNS

    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_table(TABLE)
    backend.apply(
        TABLE, WriteBatch(upserts=(record("a", 1), record("b", 2)), indexed_at=NOW)
    )
    selected: list[list[str] | None] = []
    rows = EmbeddedBackend._rows

    def recording(handle: Any, where: str, columns: list[str] | None = None) -> Any:
        selected.append(columns)
        return rows(handle, where, columns)

    backend._rows = recording  # type: ignore[method-assign]
    records = backend.read_records(TABLE, SITE, limit=10, with_body=False)
    assert [(r.uid, r.title, r.description, r.body) for r in records] == [
        ("a", "", None, ""),
        ("b", "", None, ""),
    ]
    # Every read named its columns, and none of them is a text column:
    # lance reads from disk only what is selected.
    assert selected
    for columns in selected:
        assert columns is not None
        assert not set(columns) & set(TEXT_COLUMNS)

    selected.clear()
    whole = backend.read_records(TABLE, SITE, limit=10)
    assert whole[0].title == "T"
    assert any(set(TEXT_COLUMNS) <= set(columns or ()) for columns in selected)
    backend.close()


def test_index_segments_with_an_index_without_statistics_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.schema import documents_table_name

    backend = EmbeddedBackend(tmp_path / "lancedb")
    table = documents_table_name("/sites/Plone")
    backend.ensure_table(table)
    handle = backend._handle(table)
    real = handle.index_stats
    lost = handle.list_indices()[1].name

    def stats(name: str) -> Any:
        return None if name == lost else real(name)

    monkeypatch.setattr(handle, "index_stats", stats)
    # No partial answer: the other indexes are not given without it.
    with pytest.raises(BackendReadError):
        backend.index_segments(table)
    backend.close()
