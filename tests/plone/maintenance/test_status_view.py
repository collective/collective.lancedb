"""@@lancedb-status: who may see it, and what it shows."""

from __future__ import annotations

import re
from typing import Any

import pytest
import transaction
from tests.versions import TEST_VERSION

from collective.lancedb.backend import shared
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.maintenance import status

from .conftest import Site

pytestmark = pytest.mark.plone


@pytest.mark.parametrize("user", [None, "editor"])
def test_anonymous_and_editor_are_refused(site: Site, user: str | None) -> None:
    browser = site.browser(user)
    browser.handleErrors = True
    browser.open(f"{site.url}/@@lancedb-status")
    assert "State of the full-text index" not in browser.contents
    # Refused: an error status, or Plone's login or insufficient-privileges
    # page.
    assert browser.headers["status"].split()[0] in ("401", "403") or any(
        word in browser.url for word in ("login", "insufficient-privileges")
    )


def test_site_administrator_sees_status(site: Site) -> None:
    browser = site.status()
    assert browser.headers["status"].startswith("200")
    assert "State of the full-text index" in browser.contents
    for key in ("outbox", "build_state", "manifest", "settings", "reason_counts"):
        assert f"<dt>{key}</dt>" in browser.contents
    for action in (
        "optimize",
        "scan_duplicates",
        "drop_unused",
        "build_restart",
        "mark_ready",
        "requeue_dead",
        "rebuild_start",
        "rebuild_discard",
        "rollback",
    ):
        assert f'value="{action}"' in browser.contents


def test_unreadable_item_does_not_break_the_page(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(root: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(shared, "get_backend", broken)
    browser = site.status()
    assert browser.headers["status"].startswith("200")
    assert "Could not be read" in browser.contents
    assert "<code>rows</code>" in browser.contents
    assert "<dt>outbox</dt>" in browser.contents


def test_status_never_lists_uids(site: Site) -> None:
    from plone.app.testing import SITE_OWNER_NAME
    from plone.app.testing import login
    from plone.app.testing import logout

    from plone import api

    login(site.app, SITE_OWNER_NAME)
    doc = api.content.create(site.portal, "Document", id="d1", title="secret title")
    uid = doc.UID()
    logout()
    transaction.commit()
    browser = site.status()
    assert uid not in browser.contents
    report = status.collect_status(site.portal)
    assert uid not in repr(report)


def test_site_without_profile_touches_nothing(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plone.app.testing import TEST_USER_ID
    from plone.app.testing import setRoles
    from plone.base.utils import get_installer

    from collective.lancedb.indexing import outbox

    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    get_installer(portal, integration["request"]).uninstall_product(
        "collective.lancedb"
    )

    def touched(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("touched")

    monkeypatch.setattr(shared, "get_backend", touched)
    monkeypatch.setattr(outbox, "get_outbox", touched)
    report = status.collect_status(portal)
    assert report == status.StatusReport({"installed": False}, (), ())


def test_pair_differing_from_the_writer_is_shown(site: Site) -> None:
    from collective.lancedb.compat import check_installed
    from collective.lancedb.store import STORE_KEY

    own = check_installed()
    root = site.portal._p_jar.root()
    binding = {"store_id": "s", "path": "/x", "bound_at": "t"}
    root[STORE_KEY] = {**binding, "lancedb": own.lancedb, "pylance": own.pylance}
    transaction.commit()
    report = status.collect_status(site.portal)
    assert "pair_differs_from_writer" not in report.warnings
    assert report.values["pair"]["writer"] == {
        "lancedb": own.lancedb,
        "pylance": own.pylance,
    }
    root[STORE_KEY] = {**binding, "lancedb": "0.0.1", "pylance": own.pylance}
    transaction.commit()
    report = status.collect_status(site.portal)
    assert "pair_differs_from_writer" in report.warnings
    # Shown for as long as it lasts, not once.
    assert "pair_differs_from_writer" in status.collect_status(site.portal).warnings


def test_no_writer_pair_before_the_store_is_bound(site: Site) -> None:
    report = status.collect_status(site.portal)
    assert report.values["pair"]["writer"] is None
    assert "pair_differs_from_writer" not in report.warnings


def test_paused_writing_is_explained(site: Site, tmp_path: Any) -> None:
    from collective.lancedb.catalog.build_state import READY
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings
    from collective.lancedb.maintenance import rebuild

    from ..catalog.conftest import set_marker

    assert "Writing to the table is paused" not in site.status().contents
    set_marker(site.portal, READY, table_created=True)
    with use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)):
        rebuild.start(site.portal, now=1.0)
    transaction.commit()
    contents = site.status().contents
    assert "Writing to the table is paused (rebuild)" in contents
    assert "Optimize the table is only scheduled" in contents


def test_each_button_shows_its_request_in_words(site: Site) -> None:
    import time

    from collective.lancedb.maintenance import requests

    requests.request(site.portal, "optimize", now=time.time() - 5)
    requests.record_result(
        site.portal, "drop_unused", ok=True, detail=requests.DONE, now=time.time()
    )
    requests.record_result(
        site.portal,
        "scan_duplicates",
        ok=True,
        detail=requests.SCHEDULED,
        now=time.time(),
    )
    requests.record_result(
        site.portal, "vector_rebuild", ok=True, detail=requests.DONE, now=time.time()
    )
    transaction.commit()
    contents = site.status().contents
    assert "whether it succeeded shows in worker.last_duplicate_scan." in contents
    # Build the vectors again's last result is not the end of its work.
    assert "Last: the chunks table was emptied; the vectors are built when" in contents
    # The seconds depend on how long the page took.
    assert re.search(r"Asked [5-9] seconds ago; not taken by the indexing", contents)
    assert "Last: done (" in contents


def test_confirmed_actions_show_their_cost(site: Site) -> None:
    contents = site.status().contents
    assert "not written to the index until the switch" in contents
    assert "use Index every document again afterwards" in contents


def test_vector_item_counts_the_chunk_rows(site: Site, tmp_path: Any) -> None:
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings
    from collective.lancedb.site import site_id_of

    backend = FakeBackend()
    with (
        use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)),
        shared.use_backend(backend),
    ):
        transaction.begin()
        report = status.collect_status(site.portal)
        # Before vector search ran once there is no table: no rows.
        assert report.values["vector"]["chunks"] == 0
        assert "vector.chunks" not in report.unreadable
        backend.ensure_chunks_table(chunks_table_name(site_id_of(site.portal)), 4)
        assert status.collect_status(site.portal).values["vector"]["chunks"] == 0
        assert "<dt>vector</dt>" in site.status().contents


def _status_with(site: Site, backend: Any, tmp_path: Any) -> Any:
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings

    with (
        use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)),
        shared.use_backend(backend),
    ):
        transaction.begin()
        return status.collect_status(site.portal)


def test_fragments_of_the_tables_are_shown(
    site: Site, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.backend.records import DocumentRecord
    from collective.lancedb.backend.records import FilterColumns
    from collective.lancedb.backend.records import WriteBatch
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.site import site_id_of

    backend = FakeBackend()
    active = manifest.active_table(site.portal)
    backend.ensure_table(active)
    for number in range(3):
        backend.apply(
            active,
            WriteBatch(
                upserts=(
                    DocumentRecord(
                        site_id_of(site.portal),
                        f"u{number}",
                        f"{number + 1:016x}",
                        "t",
                        None,
                        "b",
                        FilterColumns(("Anonymous",), None, None),
                        body_version=TEST_VERSION,
                        body_contract=BODY_CONTRACT,
                    ),
                ),
                indexed_at=datetime.now(UTC),
            ),
        )
    report = _status_with(site, backend, tmp_path)
    fragments = report.values["tables"]["fragments"]
    assert fragments["active"] == backend.fragment_count(active) > 0
    # The site has a vector record (made at install), but no chunks yet.
    assert fragments["chunks"] == 0
    assert "fragments_high" not in report.warnings
    backend.ensure_chunks_table(chunks_table_name(site_id_of(site.portal)), 4)
    assert (
        _status_with(site, backend, tmp_path).values["tables"]["fragments"]["chunks"]
        == 0
    )

    # More fragments than the writes that should have started an
    # optimization: it does not run, or does not finish.
    from collective.lancedb.indexing.upkeep import UpkeepSettings

    limit = 2 * UpkeepSettings().optimize_writes
    monkeypatch.setattr(backend, "fragment_count", lambda table: limit + 1)
    assert "fragments_high" in _status_with(site, backend, tmp_path).warnings
    monkeypatch.setattr(backend, "fragment_count", lambda table: limit)
    assert "fragments_high" not in _status_with(site, backend, tmp_path).warnings
    # A large table keeps a fragment per compact_target_rows rows after a
    # working optimization: that many more are no reason to warn.
    from collective.lancedb.backend.records import MaintenancePolicy

    target = MaintenancePolicy(retention_seconds=900).compact_target_rows
    monkeypatch.setattr(backend, "count_rows", lambda table: 10 * target)
    monkeypatch.setattr(backend, "count_chunks", lambda table: 10 * target)
    monkeypatch.setattr(backend, "fragment_count", lambda table: limit + 10)
    assert "fragments_high" not in _status_with(site, backend, tmp_path).warnings
    monkeypatch.setattr(backend, "fragment_count", lambda table: limit + 11)
    assert "fragments_high" in _status_with(site, backend, tmp_path).warnings


def test_unreadable_fragments_do_not_break_the_page(
    site: Site, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.errors import BackendReadError
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.maintenance import manifest

    backend = FakeBackend()
    backend.ensure_table(manifest.active_table(site.portal))

    def unreadable(table: Any) -> int:
        raise BackendReadError(table)

    monkeypatch.setattr(backend, "fragment_count", unreadable)
    report = _status_with(site, backend, tmp_path)
    assert "tables.fragments" in report.unreadable
    assert "rows" not in report.unreadable


@pytest.mark.parametrize(("count", "warned"), [(51, True), (50, False)])
def test_index_segments_are_shown_and_many_are_warned(
    site: Site, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, count: int, warned: bool
) -> None:
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.maintenance import manifest

    backend = FakeBackend()
    active = manifest.active_table(site.portal)
    backend.ensure_table(active)
    report = _status_with(site, backend, tmp_path)
    assert "index_segments" not in report.unreadable
    assert report.values["index_segments"] == backend.index_segments(active)
    assert "segments_high" not in report.warnings

    def segments(table: Any) -> dict[str, int]:
        return {"uid_idx": 1, "body_icu_idx": count}

    monkeypatch.setattr(backend, "index_segments", segments)
    report = _status_with(site, backend, tmp_path)
    assert ("segments_high" in report.warnings) is warned


def test_unreadable_index_segments_do_not_break_the_page(
    site: Site, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.errors import BackendReadError
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.maintenance import manifest

    backend = FakeBackend()
    backend.ensure_table(manifest.active_table(site.portal))

    def unreadable(table: Any) -> dict[str, int]:
        raise BackendReadError(table)

    monkeypatch.setattr(backend, "index_segments", unreadable)
    report = _status_with(site, backend, tmp_path)
    assert "index_segments" in report.unreadable
    assert "rows" not in report.unreadable
    assert "unindexed_rows" not in report.unreadable


@pytest.mark.parametrize(("bound", "warned"), [(901, True), (900, False)])
def test_retention_below_what_readers_need_is_warned(
    site: Site, monkeypatch: pytest.MonkeyPatch, bound: int, warned: bool
) -> None:
    """The form refuses a retention below what readers need; the warning
    is for what changes later (the readers' timings made longer) or a
    value written another way. At the bound itself, nothing is said."""
    from collective.lancedb import interfaces

    monkeypatch.setattr(interfaces, "retention_reader_bound", lambda: bound)
    transaction.begin()
    report = status.collect_status(site.portal)
    settings = report.values["settings"]
    assert settings["retention_seconds"] == 900  # the default
    assert settings["retention_reader_bound"] == bound
    assert ("retention_below_reader_bound" in report.warnings) is warned
