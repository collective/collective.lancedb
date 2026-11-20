"""09-F4: a failing after_apply must not lose what is still to embed.

The worker undoes what a failed hook wrote (a savepoint) and goes on with
the keyword write. Here the worker's part is played out step by step with
a real savepoint on the site's record; the hook, its failure handlers and
the ticks are the real ones.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction

from collective.lancedb import reasons
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import state_of

from .conftest import NOW
from .conftest import Site
from .conftest import gen

pytestmark = pytest.mark.plone

BLOCKS = ["off", "library", "threads"]
WHEN = ["before", "after"]
BODY_A = "alpha body one"
BODY_B = "beta body two three"
EDITORS = FilterColumns(("Editor",), None, None)


class Flow:
    """The worker's steps around the hook, with what Codex's probe did."""

    def __init__(self, site: Site) -> None:
        self.site = site
        site.setting("vector_enabled", True)
        site.write(site.doc("a", 1, BODY_A), site.doc("other", 1, "other words"))
        site.tick()
        state = state_of(site.portal)
        assert state is not None and state.state == "ready"
        self.state = state
        site.model.calls.clear()

    def block(self, how: str) -> None:
        if how == "off":
            self.site.setting("vector_enabled", False)
        elif how == "library":
            self.site.installed = False
        else:
            self.site.monkeypatch.delenv(THREADS_ENV)

    def unblock(self, how: str) -> None:
        if how == "off":
            self.site.setting("vector_enabled", True)
        elif how == "library":
            self.site.installed = True
        else:
            self.site.monkeypatch.setenv(THREADS_ENV, "2")

    def write_with_failing_hook(self, when: str, handler: str, *items: Any) -> None:
        """Write to the documents table; the hook raises ``when`` it noted
        the pending uids; the worker undoes the hook's writes and calls
        ``handler`` ("full": mark_missed with the batch and its result,
        "coarse": mark_missed with the error alone, "none": nothing)."""
        site = self.site
        batch = WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
            indexed_at=NOW,
        )
        result = site.backend.apply(site.documents, batch)
        real = vectorize.after_apply_changes

        def failing(*args: Any, **kw: Any) -> None:
            if when == "after":
                real(*args, **kw)
            raise RuntimeError("a bug in the hook")

        savepoint = transaction.savepoint()
        site.monkeypatch.setattr(vectorize, "after_apply_changes", failing)
        try:
            vectorize.after_apply(site.portal, site.backend, batch, result)
        except RuntimeError as error:
            savepoint.rollback()
            if handler == "full":
                vectorize.mark_missed(site.portal, error, batch, result)
            elif handler == "coarse":
                vectorize.mark_missed(site.portal, error)
        else:
            raise AssertionError("the hook did not fail")
        finally:
            site.monkeypatch.setattr(vectorize, "after_apply_changes", real)

    def settle(self) -> list[Any]:
        reports = []
        for _ in range(20):
            report = self.site.tick()
            reports.append(report)
            if not report.progressed:
                return reports
        raise AssertionError("the ticks did not settle")

    def chunks(self, *tokens: str) -> dict[str, list[tuple[str, int, int]]]:
        site = self.site
        page = site.backend.search_vector(
            site.chunks,
            Predicate(site.site_id, Tokens(tokens), ANY_TIME),
            [1.0] + [0.0] * 383,
            limit=1000,
        )
        found: dict[str, list[tuple[str, int, int]]] = {}
        for hit in page.hits:
            found.setdefault(hit.uid, []).append(
                (hit.generation, hit.source_start, hit.source_end)
            )
        return found

    def edit(self, generation: int, body: str) -> DocumentRecord:
        """Document "a" edited: a new body version first, as the edit's own
        transaction gives it (spec 11, E0), then its row."""
        from collective.lancedb.indexing.outbox import get_outbox
        from collective.lancedb.indexing.versions import new_body_version

        get_outbox(self.site.portal).body_versions["a"] = new_body_version()
        record: DocumentRecord = self.site.doc("a", generation, body)
        return record

    def usable(self, *tokens: str) -> dict[str, list[tuple[str, int, int]]]:
        """The chunks a vector search may use: those of the current body."""
        from collective.lancedb.security.current import current_versions

        site = self.site
        current = current_versions(site.portal)
        page = site.backend.search_vector(
            site.chunks,
            Predicate(site.site_id, Tokens(tokens), ANY_TIME),
            [1.0] + [0.0] * 383,
            limit=1000,
        )
        found: dict[str, list[tuple[str, int, int]]] = {}
        for hit in page.hits:
            if current.accepts(hit.uid, hit.body_version, hit.body_contract):
                found.setdefault(hit.uid, []).append(
                    (hit.generation, hit.source_start, hit.source_end)
                )
        return found

    def passages(self) -> list[str]:
        return [
            text
            for role, texts in self.site.model.calls
            if role == "passages"
            for text in texts
        ]


@pytest.fixture
def flow(site: Site) -> Flow:
    return Flow(site)


def assert_b_is_embedded(flow: Flow) -> None:
    # The model got body B, and the chunks are B's: its position, the
    # generation and the ACL of the later update.
    assert BODY_B in flow.passages()
    assert BODY_A not in flow.passages()
    assert flow.chunks("Editor")["a"] == [(gen(3), 0, len(BODY_B))]
    assert "a" not in flow.chunks("Anonymous")
    assert flow.state.state == "ready"
    assert len(flow.state.pending) == 0
    assert not flow.state.missed


@pytest.mark.parametrize("how", BLOCKS)
@pytest.mark.parametrize("when", WHEN)
def test_failed_hook_keeps_the_body_to_embed(flow: Flow, how: str, when: str) -> None:
    site = flow.site
    flow.block(how)
    flow.write_with_failing_hook(when, "full", flow.edit(2, BODY_B))
    # What the hook should have noted is on record, though the hook's own
    # writes were undone.
    assert dict(flow.state.pending) == {"a": 0}
    assert (flow.state.after_apply_failures, flow.state.last_error) == (
        1,
        "RuntimeError",
    )
    # Still blocked, an ACL update comes: it must not make the old chunks
    # look like the new body's.
    site.write(FilterUpdate(site.site_id, "a", gen(3), EDITORS))
    assert "a" not in flow.chunks("Editor")
    assert "a" not in flow.chunks("Anonymous")
    assert site.tick().unavailable is not None
    flow.unblock(how)
    flow.settle()
    assert_b_is_embedded(flow)
    assert "other" in flow.chunks("Anonymous")


@pytest.mark.parametrize("how", BLOCKS)
@pytest.mark.parametrize("when", WHEN)
def test_error_alone_still_gets_the_body_embedded(
    flow: Flow, how: str, when: str
) -> None:
    # The handler that knows the batch failed too, or an older caller:
    # only the error is reported. Which bodies were written is not known.
    site = flow.site
    flow.block(how)
    flow.write_with_failing_hook(when, "coarse", flow.edit(2, BODY_B))
    assert len(flow.state.pending) == 0
    assert flow.state.missed
    # An ACL update now: whatever happens to the chunks of the older body,
    # a search uses none of them.
    site.write(FilterUpdate(site.site_id, "a", gen(3), EDITORS))
    assert "a" not in flow.usable("Editor")
    assert "a" not in flow.usable("Anonymous")
    flow.unblock(how)
    flow.settle()
    assert_b_is_embedded(flow)
    assert flow.usable("Editor")["a"] == [(gen(3), 0, len(BODY_B))]


def test_error_alone_gets_the_lost_body_embedded(flow: Flow) -> None:
    # The probe's very case, without a later ACL update on the document
    # that was lost: its body was not noted, and nothing else is told.
    flow.block("off")
    flow.write_with_failing_hook("after", "coarse", flow.edit(2, BODY_B))
    # Until it is embedded, the older body's chunks are not used.
    assert "a" not in flow.usable("Anonymous")
    flow.unblock("off")
    flow.settle()
    assert BODY_B in flow.passages()
    assert flow.usable("Anonymous")["a"] == [(gen(2), 0, len(BODY_B))]
    # Trust is back: the next rescan skips what is up to date.
    flow.state.missed = True
    reports = flow.settle()
    assert sum(report.skipped for report in reports) == 2


def test_without_any_handler_the_older_body_is_not_used(flow: Flow) -> None:
    # Neither handler called: the body is not noted, and an ACL update gives
    # the older body's chunks the new generation. They carry the older
    # body's version: no search uses them, and the comparison of the chunks
    # with the documents embeds the present body (spec 11).
    site = flow.site
    flow.block("off")
    flow.write_with_failing_hook("after", "none", flow.edit(2, BODY_B))
    site.write(FilterUpdate(site.site_id, "a", gen(3), EDITORS))
    assert flow.chunks("Editor")["a"] == [(gen(3), 0, len(BODY_A))]
    assert "a" not in flow.usable("Editor")
    flow.unblock("off")
    flow.state.missed = True
    flow.settle()
    assert BODY_B in flow.passages()
    assert flow.usable("Editor")["a"] == [(gen(3), 0, len(BODY_B))]


@pytest.mark.parametrize("when", WHEN)
def test_failed_hook_with_a_delete_and_an_acl_update(flow: Flow, when: str) -> None:
    site = flow.site
    flow.write_with_failing_hook(
        when,
        "full",
        Tombstone(site.site_id, "a", gen(2)),
        FilterUpdate(site.site_id, "other", gen(2), EDITORS),
    )
    # Whether the hook reached the chunks before it failed is not known:
    # both documents are dealt with again.
    assert set(flow.state.pending) == {"a", "other"}
    flow.settle()
    assert "a" not in flow.chunks("Anonymous") and "a" not in flow.chunks("Editor")
    assert flow.chunks("Editor")["other"] == [(gen(2), 0, len("other words"))]
    assert "other" not in flow.chunks("Anonymous")
    assert len(flow.state.pending) == 0


def test_failed_hook_notes_only_what_was_written(flow: Flow) -> None:
    site = flow.site
    site.write(flow.edit(5, BODY_B))
    flow.settle()
    assert len(flow.state.pending) == 0
    # An older write that lost against the row is not a new body, nor is an
    # ACL update for a document that has no row.
    flow.write_with_failing_hook(
        "before",
        "full",
        site.doc("a", 3, "older than the row"),
        FilterUpdate(site.site_id, "ghost", gen(1), EDITORS),
    )
    assert len(flow.state.pending) == 0
    assert flow.state.after_apply_failures == 1
    assert not flow.state.distrusted and not flow.state.missed


def test_handlers_do_nothing_without_the_record(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = Site(integration["portal"], monkeypatch, record=False)
    batch = WriteBatch(upserts=(bare.doc("a"),), indexed_at=NOW)
    result = bare.backend.apply(bare.documents, batch)
    vectorize.mark_missed(bare.portal, RuntimeError("x"), batch, result)
    vectorize.mark_missed(bare.portal, RuntimeError("x"))
    assert state_of(bare.portal) is None


def test_handlers_touch_no_table(flow: Flow) -> None:
    site = flow.site
    tables = site.backend.list_tables()
    batch = WriteBatch(upserts=(site.doc("a", 2, BODY_B),), indexed_at=NOW)
    result = site.backend.apply(site.documents, batch)
    versions = [site.backend.refresh(table) for table in tables]
    vectorize.mark_missed(site.portal, RuntimeError("x"), batch, result)
    vectorize.mark_missed(site.portal, "TableMissing")
    assert [site.backend.refresh(table) for table in tables] == versions
    assert flow.state.last_error == "TableMissing"
    assert flow.state.after_apply_failures == 2


def test_site_without_chunks_notes_nothing(site: Site) -> None:
    # Vector search was never on: there are no chunks that could be wrong.
    batch = WriteBatch(upserts=(site.doc("a"),), indexed_at=NOW)
    result = site.backend.apply(site.documents, batch)
    vectorize.mark_missed(site.portal, RuntimeError("x"), batch, result)
    state = state_of(site.portal)
    assert state is not None
    assert (state.state, len(state.pending), state.distrusted) == ("absent", 0, False)
    assert site.tick().unavailable == reasons.VECTOR_DISABLED


def test_error_alone_restarts_a_scan_that_is_under_way(flow: Flow) -> None:
    # A comparison is half done: it went past "a", taking its chunks as up
    # to date. Then a body is written to "a" that nobody could note.
    site = flow.site
    site.monkeypatch.setattr(vectorize, "CURSOR_SCAN", 1)
    flow.state.missed = True
    site.tick()
    assert (flow.state.state, flow.state.cursor_uid) == ("ready", "a")
    assert flow.state.scanning
    flow.write_with_failing_hook("after", "coarse", flow.edit(2, BODY_B))
    assert flow.state.missed
    # The scan starts over instead of going on behind "a".
    flow.settle()
    assert BODY_B in flow.passages()
    assert flow.chunks("Anonymous")["a"] == [(gen(2), 0, len(BODY_B))]
    assert (flow.state.state, flow.state.scanning) == ("ready", False)
    assert not flow.state.distrusted


def test_error_alone_notes_nothing_for_a_site_without_chunks(site: Site) -> None:
    vectorize.mark_missed(site.portal, RuntimeError("x"))
    state = state_of(site.portal)
    assert state is not None
    assert (state.state, state.missed, state.distrusted) == ("absent", False, False)
    # The failure is counted for the status page, and nothing else: no
    # warning about a scan on a site that never used vector search.
    assert (state.after_apply_failures, state.last_error) == (1, "RuntimeError")
