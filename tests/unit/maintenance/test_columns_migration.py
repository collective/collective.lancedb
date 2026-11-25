"""The one change of columns read through instead of refused: a table of
the version before the dates. Searches go on; writes wait until the
writer has added the columns and recorded them."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from ZODB.POSException import ConflictError

from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.backend.schema import table_schema_before_dates
from collective.lancedb.indexing.plone import EXTRACTOR_VERSION
from collective.lancedb.maintenance import columns
from collective.lancedb.maintenance import manifest

from .test_manifest import stored

#: The columns hash the version before the dates recorded (computed by
#: that version's code, 2892b07): the fixed point of the exception.
BEFORE_DATES = "8a0c873a8f579cc7"


def recorded(site: Any, **versions: str) -> None:
    manifest.record_first_build(site)
    stored(site)["versions"] = dict(stored(site)["versions"], **versions)


def test_the_hash_before_the_dates_is_that_version_s() -> None:
    assert manifest.PREVIOUS_COLUMNS_HASH == BEFORE_DATES
    # The same as the hash of that version's columns.
    columns = [[field.name, str(field.type)] for field in table_schema_before_dates()]
    assert manifest._hash(columns) == BEFORE_DATES
    assert manifest.columns_hash() != BEFORE_DATES


def test_the_dates_are_in_the_columns_hash() -> None:
    assert manifest.columns_hash() == manifest._hash(
        [[field.name, str(field.type)] for field in table_schema()]
    )


def test_a_table_before_the_dates_is_searched(site: Any) -> None:
    from collective.lancedb.catalog.gate import columns_differ

    recorded(site, columns=BEFORE_DATES)
    assert columns_differ(site) is False
    # Not a sign that it may be written.
    assert manifest.writes_held(site) == "columns"
    assert manifest.columns_migratable(site) is True


def test_other_columns_are_still_refused(site: Any) -> None:
    from collective.lancedb.catalog.gate import columns_differ

    recorded(site, columns="0123456789abcdef")
    assert columns_differ(site) is True
    assert manifest.columns_migratable(site) is False


def test_the_exception_does_not_hide_another_schema(site: Any) -> None:
    from collective.lancedb.catalog.gate import columns_differ

    recorded(site, columns=BEFORE_DATES, schema="documents-0")
    assert columns_differ(site) is True
    assert manifest.writes_held(site) == "schema"
    assert manifest.columns_migratable(site) is False


def test_recording_the_columns_changes_the_columns_only(site: Any) -> None:
    recorded(site, columns=BEFORE_DATES, extractor="extract-2")
    assert manifest.record_columns_migrated(site) is True
    versions = stored(site)["versions"]
    assert versions["columns"] == manifest.columns_hash()
    # The rows were not extracted again: the reindex is still asked for.
    assert versions["extractor"] == "extract-2"
    assert manifest.writes_held(site) is None
    drift = manifest.check_drift(manifest.read(site), manifest.current_versions())
    assert set(drift.stale) == {"extractor"}


def test_only_the_known_change_is_recorded(site: Any) -> None:
    recorded(site, columns="0123456789abcdef")
    assert manifest.record_columns_migrated(site) is False
    assert stored(site)["versions"]["columns"] == "0123456789abcdef"
    recorded(site, columns=BEFORE_DATES, schema="documents-0")
    assert manifest.record_columns_migrated(site) is False


def test_the_extraction_reads_the_dates() -> None:
    assert EXTRACTOR_VERSION == "extract-3"


# -- the writer's step: the columns first, then the record -----------------------


TABLE = documents_table_name("plone")


class Keep:
    def __init__(self, owner: Lease) -> None:
        self.owner = owner

    def may_continue(self) -> bool:
        return self.owner.keep


class Lease:
    def __init__(self) -> None:
        self.held = True
        self.keep = True
        self.keepalives = 0

    def ok(self) -> bool:
        return self.held

    @contextmanager
    def keepalive(self) -> Iterator[Keep]:
        self.keepalives += 1
        yield Keep(self)


@pytest.fixture(params=["fake", pytest.param("lancedb", marks=pytest.mark.lancedb)])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "fake":
        from collective.lancedb.backend.fake import FakeBackend

        found: Any = FakeBackend()
    else:
        from collective.lancedb.backend.embedded import EmbeddedBackend

        found = EmbeddedBackend(tmp_path / "db")
    yield found
    if hasattr(found, "close"):
        found.close()


def older_table(backend: Any) -> None:
    if hasattr(backend, "uri"):
        import lancedb

        backend.uri.mkdir(parents=True, exist_ok=True)
        lancedb.connect(str(backend.uri)).create_table(
            TABLE, schema=table_schema_before_dates()
        )
    else:
        from collective.lancedb.backend.fake import _Table

        backend._tables[TABLE] = _Table(schema=table_schema_before_dates())


def migrate(site: Any, backend: Any, lease: Lease) -> Any:
    return columns.migrate(
        site, backend, TABLE, lease_ok=lease.ok, keepalive=lease.keepalive
    )


def test_the_columns_are_added_and_then_recorded(site: Any, backend: Any) -> None:
    older_table(backend)
    recorded(site, columns=BEFORE_DATES)
    lease = Lease()
    assert migrate(site, backend, lease) is True
    assert backend.document_table_shape(TABLE) == "current"
    assert stored(site)["versions"]["columns"] == manifest.columns_hash()
    assert lease.keepalives == 1


def test_a_table_already_brought_up_to_date_is_only_recorded(
    site: Any, backend: Any
) -> None:
    # The columns were added, then the transaction of the record was lost.
    older_table(backend)
    backend.add_document_columns(TABLE)
    recorded(site, columns=BEFORE_DATES)
    assert migrate(site, backend, Lease()) is True
    assert stored(site)["versions"]["columns"] == manifest.columns_hash()


def test_a_lost_lease_adds_nothing_and_records_nothing(site: Any, backend: Any) -> None:
    older_table(backend)
    recorded(site, columns=BEFORE_DATES)
    lease = Lease()
    lease.held = False
    assert migrate(site, backend, lease) is None
    assert backend.document_table_shape(TABLE) == "older"
    assert stored(site)["versions"]["columns"] == BEFORE_DATES


def test_a_failure_to_add_keeps_writes_held(
    site: Any,
    backend: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    older_table(backend)
    recorded(site, columns=BEFORE_DATES)

    def refuse(*args: Any, **kw: Any) -> Any:
        from collective.lancedb.backend.errors import BackendError

        raise BackendError("the commit failed")

    monkeypatch.setattr(backend, "add_document_columns", refuse)
    assert migrate(site, backend, Lease()) is False
    assert stored(site)["versions"]["columns"] == BEFORE_DATES
    assert manifest.writes_held(site) == "columns"
    assert "could not be added to the documents table" in caplog.text


def test_a_conflict_while_adding_is_raised(
    site: Any, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_table(backend)
    recorded(site, columns=BEFORE_DATES)

    def conflict(*args: Any, **kw: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(backend, "add_document_columns", conflict)
    with pytest.raises(ConflictError):
        migrate(site, backend, Lease())


def test_a_table_of_another_shape_is_not_recorded(site: Any, backend: Any) -> None:
    import pyarrow as pa

    if hasattr(backend, "uri"):
        import lancedb

        backend.uri.mkdir(parents=True, exist_ok=True)
        lancedb.connect(str(backend.uri)).create_table(
            TABLE, schema=pa.schema([("other", pa.int64())])
        )
    else:
        backend._create_foreign_table(TABLE)
    recorded(site, columns=BEFORE_DATES)
    assert migrate(site, backend, Lease()) is False
    assert stored(site)["versions"]["columns"] == BEFORE_DATES


class Conflicts:
    """LanceDB's ``add_columns`` that fails once as a commit conflict does,
    running ``then`` before the backend's own retry tries again."""

    def __init__(
        self, backend: Any, monkeypatch: pytest.MonkeyPatch, then: Any
    ) -> None:
        from collective.lancedb.backend import embedded as embedded_module

        monkeypatch.setattr(embedded_module, "_RETRY_WAIT", 0.0)
        handle_type = type(backend._open(TABLE))
        original = handle_type.add_columns
        self.calls = 0

        def add_columns(handle: Any, *args: Any, **kw: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                then()
                raise RuntimeError("Commit conflict for version 7")
            return original(handle, *args, **kw)

        monkeypatch.setattr(handle_type, "add_columns", add_columns)


@pytest.mark.parametrize("lose", ["lease", "keepalive", "nothing"])
def test_each_try_asks_whether_the_writer_may_go_on(
    site: Any, backend: Any, monkeypatch: pytest.MonkeyPatch, lose: str
) -> None:
    if not hasattr(backend, "uri"):
        pytest.skip("the retry of commit conflicts is LanceDB's")
    older_table(backend)
    recorded(site, columns=BEFORE_DATES)
    lease = Lease()

    def then() -> None:
        if lose == "lease":
            lease.held = False
        elif lose == "keepalive":
            lease.keep = False

    conflicts = Conflicts(backend, monkeypatch, then)
    found = migrate(site, backend, lease)
    if lose == "nothing":
        assert (found, conflicts.calls) == (True, 2)
        assert backend.document_table_shape(TABLE) == "current"
    else:
        assert (found, conflicts.calls) == (None, 1)
        assert backend.document_table_shape(TABLE) == "older"
        assert stored(site)["versions"]["columns"] == BEFORE_DATES
