"""What after_apply reports: the rows it wrote to the chunks table.

The worker counts them towards the upkeep of that table, once the tick
is committed. Permission updates and deletions write rows without any
embedding, so nothing else would count them.
"""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import state_of

from .conftest import NOW
from .conftest import Site
from .conftest import gen

pytestmark = pytest.mark.plone

EDITORS = FilterColumns(("Editor",), None, None)
LONG = " ".join(f"word{n} goes here." for n in range(400))


def send(site: Site, *items: Any) -> Any:
    """Write to the documents table and call the hook; what it returns."""
    batch = WriteBatch(
        upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
        deletes=tuple(i for i in items if isinstance(i, Tombstone)),
        filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
        indexed_at=NOW,
    )
    result = site.backend.apply(site.documents, batch)
    return vectorize.after_apply(site.portal, site.backend, batch, result)


def rows_of(site: Site, uid: str) -> int:
    page = site.backend.search_vector(
        site.chunks,
        Predicate(site.site_id, Tokens(("Anonymous", "Editor")), ANY_TIME),
        [1.0] + [0.0] * 383,
        limit=1000,
    )
    return sum(1 for hit in page.hits if hit.uid == uid)


@pytest.fixture
def ready(site: Site) -> Site:
    site.setting("vector_enabled", True)
    site.write(
        site.doc("long", 1, LONG), site.doc("b", 1, "short"), site.doc("c", 1, "tiny")
    )
    for _ in range(20):
        if not site.tick().progressed:
            break
    state = state_of(site.portal)
    assert state is not None and state.state == "ready" and not state.pending
    # A document of several chunks, to tell rows from documents.
    assert rows_of(site, "long") > 1
    assert rows_of(site, "b") == 1
    return site


def test_permission_update_reports_the_chunk_rows(ready: Site) -> None:
    rows = rows_of(ready, "long")
    written = send(ready, FilterUpdate(ready.site_id, "long", gen(2), EDITORS))
    assert dict(written) == {ready.chunks: rows}


def test_deletion_reports_the_chunk_rows(ready: Site) -> None:
    rows = rows_of(ready, "long")
    written = send(ready, Tombstone(ready.site_id, "long", gen(2)))
    assert dict(written) == {ready.chunks: rows}
    assert rows_of(ready, "long") == 0


def test_both_report_the_sum(ready: Site) -> None:
    rows = rows_of(ready, "long")
    written = send(
        ready,
        Tombstone(ready.site_id, "long", gen(2)),
        FilterUpdate(ready.site_id, "b", gen(2), EDITORS),
        FilterUpdate(ready.site_id, "c", gen(2), EDITORS),
    )
    assert dict(written) == {ready.chunks: rows + 2}


def test_update_of_a_waiting_document_reports_its_removed_rows(ready: Site) -> None:
    # The body waits to be embedded: a permission update removes the old
    # chunks instead of updating them. Removing writes too.
    rows = rows_of(ready, "long")
    assert dict(send(ready, ready.doc("long", 2, "a new body"))) == {}
    written = send(ready, FilterUpdate(ready.site_id, "long", gen(3), EDITORS))
    assert dict(written) == {ready.chunks: rows}


def test_nothing_written_reports_nothing(ready: Site) -> None:
    # A body alone only waits; a document without chunks has no row to
    # update or remove; an update that lost against the row is not applied.
    assert dict(send(ready, ready.doc("new", 1, "words"))) == {}
    assert dict(send(ready, FilterUpdate(ready.site_id, "new", gen(2), EDITORS))) == {}
    assert dict(send(ready, Tombstone(ready.site_id, "new", gen(3)))) == {}
    assert (
        dict(send(ready, FilterUpdate(ready.site_id, "ghost", gen(1), EDITORS))) == {}
    )
    assert dict(send(ready)) == {}


def test_site_without_chunks_reports_nothing(site: Site) -> None:
    assert dict(send(site, site.doc("a"))) == {}
    assert dict(send(site, Tombstone(site.site_id, "a", gen(2)))) == {}


def test_site_without_the_record_reports_nothing(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = Site(integration["portal"], monkeypatch, record=False)
    assert dict(send(bare, bare.doc("a"))) == {}


def test_turned_off_still_reports_what_it_wrote(ready: Site) -> None:
    # Off, permission updates and deletions go on reaching the chunks.
    ready.setting("vector_enabled", False)
    written = send(ready, FilterUpdate(ready.site_id, "b", gen(2), EDITORS))
    assert dict(written) == {ready.chunks: 1}


def test_table_about_to_be_emptied_reports_nothing(ready: Site) -> None:
    state = state_of(ready.portal)
    assert state is not None
    state.schedule_reset()
    assert dict(send(ready, Tombstone(ready.site_id, "b", gen(2)))) == {}


def test_failed_write_reports_what_was_written_before(
    ready: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = rows_of(ready, "long")

    def broken(*args: Any, **kw: Any) -> int:
        raise RuntimeError("no update today")

    monkeypatch.setattr(ready.backend, "update_chunk_filters", broken)
    written = send(
        ready,
        Tombstone(ready.site_id, "long", gen(2)),
        FilterUpdate(ready.site_id, "b", gen(2), EDITORS),
    )
    # The deletion made its rows before the update failed.
    assert dict(written) == {ready.chunks: rows}
    state = state_of(ready.portal)
    assert state is not None and state.missed


def settle(site: Site) -> dict[Any, int]:
    """Tick until nothing moves; the rows the ticks reported, by table."""
    total: dict[Any, int] = {}
    for _ in range(20):
        report = site.tick()
        for table, rows in report.written.items():
            total[table] = total.get(table, 0) + rows
        if not report.progressed:
            return total
    raise AssertionError("the ticks did not settle")


def test_tick_reports_the_rows_of_a_document_that_is_gone(ready: Site) -> None:
    # The hook failed for a deletion: the uid waits, and the tick removes
    # the chunks. Removing them is a write to the table like any other.
    rows = rows_of(ready, "long")
    batch = WriteBatch(
        deletes=(Tombstone(ready.site_id, "long", gen(2)),), indexed_at=NOW
    )
    result = ready.backend.apply(ready.documents, batch)
    vectorize.mark_missed(ready.portal, RuntimeError("x"), batch, result)
    assert settle(ready) == {ready.chunks: rows}
    assert rows_of(ready, "long") == 0


def test_tick_reports_the_chunks_a_shorter_body_no_longer_has(ready: Site) -> None:
    rows = rows_of(ready, "long")
    ready.write(ready.doc("long", 2, "short now"))
    # One row written, the others removed.
    assert settle(ready) == {ready.chunks: rows}
    assert rows_of(ready, "long") == 1


def test_tick_reports_nothing_for_a_gone_document_without_chunks(ready: Site) -> None:
    state = state_of(ready.portal)
    assert state is not None
    state.add_pending("never")
    assert settle(ready) == {}
    assert len(state.pending) == 0


def test_tick_reports_removed_rows_when_writing_set_by_set(
    ready: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write of several sets at once fails: the tick writes them one by
    # one, and still reports what each removed.
    rows = rows_of(ready, "long")
    batch = WriteBatch(
        deletes=(
            Tombstone(ready.site_id, "long", gen(2)),
            Tombstone(ready.site_id, "b", gen(2)),
        ),
        indexed_at=NOW,
    )
    result = ready.backend.apply(ready.documents, batch)
    vectorize.mark_missed(ready.portal, RuntimeError("x"), batch, result)
    real = ready.backend.replace_chunk_sets
    calls: list[int] = []

    def one_at_a_time(table: Any, documents: Any, items: Any) -> Any:
        calls.append(len(items))
        if len(items) > 1:
            raise RuntimeError("too many at once")
        return real(table, documents, items)

    monkeypatch.setattr(ready.backend, "replace_chunk_sets", one_at_a_time)
    assert settle(ready) == {ready.chunks: rows + 1}
    assert calls[:3] == [2, 1, 1]
