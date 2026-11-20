"""The rebuild on real tables."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest
from OFS.Folder import Folder
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION
from zope.annotation.attribute import AttributeAnnotations
from zope.annotation.interfaces import IAttributeAnnotatable
from zope.component import provideAdapter
from zope.interface import alsoProvides

from collective.lancedb.backend import embedded
from collective.lancedb.backend import schema
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from collective.lancedb.site import site_id_of
from collective.lancedb.text.syntax import parse_catalog_text

pytestmark = pytest.mark.lancedb

NOW = 1_800_000_000.0
WHEN = datetime(2027, 1, 1, tzinfo=UTC)


class Keep:
    def may_continue(self) -> bool:
        return True


@contextmanager
def keepalive() -> Iterator[Keep]:
    yield Keep()


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    provideAdapter(AttributeAnnotations)
    found = Folder("plone")
    alsoProvides(found, IAttributeAnnotatable)
    manifest.create_mappings(found)
    monkeypatch.setattr(build_store, "load", lambda site: Marker(READY))
    with use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)):
        yield found


def table(site: Any, seq: int) -> Any:
    return schema.documents_table_name(site_id_of(site), seq)


def record(site: Any, uid: str, body: str) -> DocumentRecord:
    return DocumentRecord(
        site_id=site_id_of(site),
        uid=uid,
        generation="0" * 16,
        title=f"title {uid}",
        description=None,
        body=body,
        filters=FilterColumns(("Anonymous",), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def run_rebuild(site: Any, backend: Any, state: Any) -> rebuild.RebuildProgress:
    rebuild.start(site, now=NOW)
    for _ in range(100):
        progress = rebuild.advance(
            site, backend, state, now=NOW, lease_ok=lambda: True, keepalive=keepalive
        )
        if progress.switched or progress.failed_reason:
            return progress
    raise AssertionError("the rebuild did not end")


def matches(backend: Any, site: Any, name: Any, text: str) -> set[str]:
    node = parse_catalog_text(text).node
    predicate = Predicate(site_id=site_id_of(site), acl=UNRESTRICTED, dates=ANY_TIME)
    return set(backend.match_uids(name, predicate, node, current=EVERY_UID).ranks)


def stemming_plan() -> tuple[Any, ...]:
    """An index plan of another version: the body's ICU index stems words."""
    plan = []
    for spec in schema.INDEX_PLAN:
        if spec.column == "body_icu":
            options = {**spec.options, "stem": True, "language": "English"}
            spec = dataclasses.replace(spec, options=options)
        plan.append(spec)
    return tuple(plan)


def test_rebuild_with_changed_index_plan_changes_matches(
    site: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = EmbeddedBackend(tmp_path / "lance")
    first = table(site, 1)
    with monkeypatch.context() as patch:
        patch.setattr(embedded, "INDEX_PLAN", stemming_plan())
        backend.ensure_table(first)
    backend.apply(
        first,
        WriteBatch(
            upserts=(record(site, "u1", "the dogs were running"),), indexed_at=WHEN
        ),
    )
    manifest.record_first_build(site)
    backend.maintain(first, MaintenancePolicy(retention_seconds=900))
    # The old table's index stems "run" and "running" alike.
    assert matches(backend, site, first, "run") == {"u1"}
    progress = run_rebuild(site, backend, WriterState())
    assert progress.switched
    active = manifest.active_table(site)
    assert active == table(site, 2)
    # The new table has the code's index: no stemming.
    assert matches(backend, site, active, "run") == set()
    assert matches(backend, site, active, "running") == {"u1"}


def test_copy_from_table_with_old_derived_columns(site: Any, tmp_path: Path) -> None:
    uri = tmp_path / "lance"
    first = table(site, 1)
    # A table written by an older version: one derived column under another
    # name, and no index (the new table makes its own).
    old_schema = pa.schema(
        [
            *schema.DOCUMENTS_SCHEMA,
            *(
                pa.field("title_old" if name == "title_icu" else name, pa.string())
                for name in schema.DERIVED_COLUMNS
            ),
        ]
    )
    row = document_row(record(site, "u1", "copied body"), WHEN)
    row["title_old"] = row.pop("title_icu")
    lancedb.connect(uri).create_table(first, pa.Table.from_pylist([row], old_schema))
    manifest.record_first_build(site)
    backend = EmbeddedBackend(uri)
    progress = run_rebuild(site, backend, WriterState())
    assert progress.switched, progress
    copied = backend.read_records(table(site, 2), site_id_of(site), limit=10)
    assert copied == [record(site, "u1", "copied body")]
    assert matches(backend, site, table(site, 2), "copied") == {"u1"}


def test_old_handle_still_reads_previous_table_after_switch(
    site: Any, tmp_path: Path
) -> None:
    uri = tmp_path / "lance"
    backend = EmbeddedBackend(uri)
    first = table(site, 1)
    backend.ensure_table(first)
    backend.apply(
        first, WriteBatch(upserts=(record(site, "u1", "kept words"),), indexed_at=WHEN)
    )
    manifest.record_first_build(site)
    reader = ReadOnlyBackend(uri)
    # A search opened the old table before the switch.
    assert matches(reader, site, first, "kept") == {"u1"}
    state = WriterState()
    assert run_rebuild(site, backend, state).switched
    published = state.published()
    assert published is not None and published.table == table(site, 2)
    # The previous table is kept: the old name still reads.
    assert manifest.previous_table(site) == first
    assert matches(reader, site, first, "kept") == {"u1"}
    assert matches(reader, site, table(site, 2), "kept") == {"u1"}


def test_missing_new_table_is_reported_not_created(site: Any, tmp_path: Path) -> None:
    # A reader whose directory does not show the new table yet (another
    # host): it reports the table missing and never creates it.
    uri = tmp_path / "lance"
    backend = EmbeddedBackend(uri)
    backend.ensure_table(table(site, 1))
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=NOW)
    reader = ReadOnlyBackend(uri)
    active = manifest.active_table(site)
    with pytest.raises(TableMissing):
        matches(reader, site, active, "word")
    assert not reader.table_exists(active)
    assert active not in EmbeddedBackend(uri).list_tables()


def drop_unused(site: Any, backend: Any) -> list[Any]:
    """What the worker does for the action drop_unused."""
    dropped = manifest.unused_tables(site, backend)
    for name in dropped:
        backend.drop_table(name)
    return dropped


def opens(backend: Any, name: Any) -> bool:
    try:
        backend.refresh(name)
        backend.count_rows(name)
    except TableMissing:
        return False
    return True


def test_unused_tables_go_and_the_tables_in_use_stay(site: Any, tmp_path: Path) -> None:
    """The rule of the tables that may be deleted (spec 08 5.3 item 9), on
    LanceDB: after a switch and in the middle of a rebuild, deleting the
    unused tables leaves the current, the previous and the building table
    able to open, and another site's tables alone."""
    backend = EmbeddedBackend(tmp_path / "lance")
    first = table(site, 1)
    backend.ensure_table(first)
    backend.apply(
        first, WriteBatch(upserts=(record(site, "u1", "some text"),), indexed_at=WHEN)
    )
    manifest.record_first_build(site)
    stray = table(site, 7)  # a leftover numbered table of this site
    backend.ensure_table(stray)
    other = schema.documents_table_name(site_id_of(site) + "x", 2)
    backend.ensure_table(other)
    # A name that starts like this site's but is not of its form.
    lookalike = type(first)(f"{first}x")
    backend.ensure_table(lookalike)

    assert run_rebuild(site, backend, WriterState()).switched
    current, previous = manifest.active_table(site), manifest.previous_table(site)
    assert (current, previous) == (table(site, 2), first)
    assert drop_unused(site, backend) == [stray]
    assert opens(backend, current) and opens(backend, previous)
    assert not opens(backend, stray)

    # A second rebuild, stopped after making its table.
    backend.ensure_table(stray)
    rebuild.start(site, now=NOW)
    rebuild.advance(
        site,
        backend,
        WriterState(),
        now=NOW,
        lease_ok=lambda: True,
        keepalive=keepalive,
    )
    building = manifest.build_table(site)
    assert building is not None and opens(backend, building)
    assert drop_unused(site, backend) == [stray]
    for name in (current, previous, building):
        assert opens(backend, name), name
    assert not opens(backend, stray)
    # Another site's table, and a name only starting like this site's, stay.
    assert opens(backend, other)
    assert opens(backend, lookalike)
