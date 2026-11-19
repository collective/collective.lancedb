"""request_rescan: ask for the chunks to be compared with every document.

For a caller that knows that writes to the documents table may not have
reached the chunks (a hook that never ran because its tick was aborted
after the table was written), and that has nothing else to say about
them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import state_of

from .conftest import NOW
from .conftest import Site
from .conftest import gen

pytestmark = pytest.mark.plone


def settle(site: Site) -> list[Any]:
    reports = []
    for _ in range(20):
        report = site.tick()
        reports.append(report)
        if not report.progressed:
            return reports
    raise AssertionError("the ticks did not settle")


def ready(site: Site) -> Any:
    site.setting("vector_enabled", True)
    site.write(site.doc("a", 1, "alpha words"), site.doc("b", 1, "beta words"))
    settle(site)
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"
    site.model.calls.clear()
    return state


def test_request_marks_the_record_and_nothing_else(site: Site) -> None:
    state = ready(site)
    versions = [site.backend.refresh(table) for table in site.backend.list_tables()]
    assert vectorize.request_rescan(site.portal) is True
    assert state.missed
    # Not the heavier mark, which has every document embedded again.
    assert not state.distrusted
    assert (state.state, len(state.pending)) == ("ready", 0)
    assert (state.after_apply_failures, state.last_error) == (0, None)
    tables = site.backend.list_tables()
    assert [site.backend.refresh(table) for table in tables] == versions
    # The next tick that can embed starts the comparison; with nothing
    # amiss it embeds nothing.
    reports = settle(site)
    assert reports[0].state_changed
    assert sum(report.skipped for report in reports) == 2
    assert sum(report.done for report in reports) == 0
    assert state.state == "ready" and not state.missed
    assert site.model.calls == []


def test_rescan_removes_chunks_a_lost_deletion_left_on_lancedb(
    integration: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The table took the tombstone, and the tick was aborted before the
    # hook ran: the chunks are still there and the record knows nothing.
    site = Site(integration["portal"], monkeypatch)
    (tmp_path / "db").mkdir()
    site.backend = EmbeddedBackend(tmp_path / "db")  # type: ignore[assignment]
    try:
        site.backend.ensure_table(site.documents)
        state = ready(site)
        assert set(site.backend.chunk_generations(site.chunks, ["a", "b"])) == {
            "a",
            "b",
        }
        site.backend.apply(
            site.documents,
            WriteBatch(deletes=(Tombstone(site.site_id, "a", gen(2)),), indexed_at=NOW),
        )
        # Only the tombstone's row is left of the document.
        assert site.backend.row_states(site.documents, ["a"])["a"].is_deleted
        assert (state.state, state.missed, len(state.pending)) == ("ready", False, 0)
        # Without the request nothing happens, tick after tick.
        assert not site.tick().progressed
        assert "a" in site.backend.chunk_generations(site.chunks, ["a"])

        assert vectorize.request_rescan(site.portal) is True
        settle(site)
        assert site.backend.chunk_generations(site.chunks, ["a", "b"]) == {"b": gen(1)}
        assert state.state == "ready" and not state.missed
        assert site.model.calls == []
    finally:
        site.backend.close()


def test_request_waits_while_the_process_cannot_embed(site: Site) -> None:
    state = ready(site)
    site.setting("vector_enabled", False)
    assert vectorize.request_rescan(site.portal) is True
    assert site.tick().unavailable is not None
    assert state.missed and state.state == "ready"
    site.setting("vector_enabled", True)
    assert site.tick().state_changed
    assert not state.missed


def test_request_does_nothing_without_the_record(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = Site(integration["portal"], monkeypatch, record=False)
    assert vectorize.request_rescan(bare.portal) is False
    assert state_of(bare.portal) is None


def test_request_does_nothing_for_a_site_without_chunks(site: Site) -> None:
    # Vector search was never on: there are no chunks to compare.
    assert vectorize.request_rescan(site.portal) is False
    state = state_of(site.portal)
    assert state is not None
    assert (state.state, state.missed, state.distrusted) == ("absent", False, False)
