"""Actions on @@lancedb-status: POST only, with a token and a confirmation."""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from zExceptions import Forbidden

from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import requests

from .conftest import Site

pytestmark = pytest.mark.plone


def test_get_does_not_run_actions(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    monkeypatch.setattr(actions, "run", lambda *a, **k: ran.append("x") or "")
    warm_up(site)
    last = site.db.lastTransaction()
    browser = site.browser("siteadmin")
    browser.open(f"{site.url}/@@lancedb-status?action=build_restart&confirm=1")
    assert browser.headers["status"].startswith("200")
    assert ran == []
    assert site.db.lastTransaction() == last


def warm_up(site: Site) -> None:
    """Plone stores its portlet assignments on the first page it renders."""
    site.browser("siteadmin").open(site.url)


def test_status_get_does_not_write(site: Site) -> None:
    warm_up(site)
    last = site.db.lastTransaction()
    site.status()
    site.status()
    assert site.db.lastTransaction() == last


def test_post_without_token_is_refused(site: Site) -> None:
    with pytest.raises(Forbidden):
        site.post("requeue_dead", token=False)
    transaction.begin()
    assert requests.pending(site.portal) == {}


def test_post_with_valid_token_is_accepted(site: Site) -> None:
    browser = site.post("requeue_dead")
    assert browser.headers["status"].startswith("200")
    assert "Retry failed jobs: 0 failed jobs are queued again" in browser.contents


def test_unknown_action_is_a_bad_request(site: Site) -> None:
    browser = site.post("drop_everything")
    assert browser.headers["status"].startswith("400")


def test_editor_cannot_post(site: Site) -> None:
    transaction.begin()
    before = manifest.read(site.portal)
    browser = site.browser("editor")
    browser.handleErrors = True
    browser.open(
        f"{site.url}/@@lancedb-status",
        data="action=build_restart&confirm=1&_authenticator=x",
    )
    assert "built again from empty" not in browser.contents
    transaction.begin()
    assert manifest.read(site.portal) == before


def test_destructive_action_needs_confirm(site: Site) -> None:
    from collective.lancedb.catalog.build_state import READY

    from ..catalog.conftest import set_marker

    set_marker(site.portal, READY, table_created=True)
    transaction.commit()
    before = manifest.read(site.portal)
    browser = site.post("build_restart")
    assert "tick the confirmation" in browser.contents
    transaction.begin()
    assert manifest.read(site.portal) == before
    browser = site.post("build_restart", confirm="1")
    assert "built again from empty, in table 2" in browser.contents
    transaction.begin()
    found = manifest.read(site.portal)
    assert found is not None and found.fresh_pending and found.active == 2
    marker = build_store.load(site.portal)
    assert isinstance(marker, Marker) and marker.state == NOT_BUILT
    # The build starts over in the same transaction.
    progress = get_outbox(site.portal).build_progress()
    assert progress is not None and progress.restart


def test_optimize_is_requested_not_run_in_request(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_backend(root: Any) -> Any:
        raise AssertionError("the request must not reach LanceDB")

    from collective.lancedb.backend import shared

    monkeypatch.setattr(shared, "get_backend", no_backend)
    monkeypatch.setattr(
        "collective.lancedb.maintenance.status._lance_items", lambda c: None
    )
    browser = site.post("optimize")
    assert "asked" in browser.contents
    transaction.begin()
    assert list(requests.pending(site.portal)) == ["optimize"]


def test_drop_unused_needs_confirm_and_is_only_requested(site: Site) -> None:
    browser = site.post("drop_unused")
    assert "tick the confirmation" in browser.contents
    transaction.begin()
    assert requests.pending(site.portal) == {}
    browser = site.post("drop_unused", confirm="1")
    assert "asked" in browser.contents
    transaction.begin()
    assert list(requests.pending(site.portal)) == ["drop_unused"]


def test_rebuild_start_runs_in_the_request(site: Site, tmp_path: Any) -> None:
    from collective.lancedb.backend import shared
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings

    # The page shows the status, which would open this process's backend.
    with (
        use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)),
        shared.use_backend(FakeBackend()),
    ):
        _start_and_discard(site)


def _start_and_discard(site: Site) -> None:
    from collective.lancedb.catalog.build_state import READY

    from ..catalog.conftest import set_marker

    browser = site.post("rebuild_start", confirm="1")
    assert "refused (the index is not built yet)" in browser.contents
    transaction.begin()
    assert manifest.writes_held(site.portal) is None
    set_marker(site.portal, READY, table_created=True)
    transaction.commit()
    browser = site.post("rebuild_start")
    assert "tick the confirmation" in browser.contents
    browser = site.post("rebuild_start", confirm="1")
    assert "copied into table 2" in browser.contents
    transaction.begin()
    assert manifest.writes_held(site.portal) == "rebuild"
    # Nothing is asked of the worker: the hold is the request.
    assert requests.pending(site.portal) == {}
    browser = site.post("rebuild_discard")
    assert "the rebuild is discarded" in browser.contents
    transaction.begin()
    assert manifest.writes_held(site.portal) is None


def test_rollback_without_previous_is_refused(site: Site) -> None:
    browser = site.post("rollback", confirm="1")
    assert "refused (there is no previous table)" in browser.contents


def test_refused_action_shows_the_reason(site: Site) -> None:
    browser = site.post("drop_previous", confirm="1")
    assert "refused (there is no previous table)" in browser.contents


#: Actions that need the site's records of its tables and failed with a
#: server error without them (checked before the fix).
NEED_RECORDS = ("rebuild_start", "rebuild_discard", "build_restart")
#: Actions that read the record and failed with a server error when it
#: could not be read.
READ_RECORD = (
    "rebuild_start",
    "rollback",
    "drop_previous",
    "build_restart",
    "mark_ready",
)
MISSING = "apply the profile of collective.lancedb again"
BROKEN = "the record of the site's tables cannot be read"


def _ready(site: Site) -> None:
    from collective.lancedb.catalog.build_state import READY

    from ..catalog.conftest import set_marker

    set_marker(site.portal, READY, table_created=True)


def _post_as_writer(site: Site, tmp_path: Any, name: str) -> Any:
    from collective.lancedb.backend import shared
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings

    with (
        use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)),
        shared.use_backend(FakeBackend()),
    ):
        return site.post(name, confirm="1")


@pytest.mark.parametrize("name", NEED_RECORDS)
def test_action_without_records_is_refused_with_the_fix(
    site: Site, tmp_path: Any, name: str
) -> None:
    from zope.annotation.interfaces import IAnnotations

    _ready(site)
    annotations = IAnnotations(site.portal)
    for key in (manifest.MANIFEST_KEY, manifest.REBUILD_KEY):
        del annotations[key]
    transaction.commit()
    browser = _post_as_writer(site, tmp_path, name)
    assert browser.headers["status"].startswith("200")
    assert f"refused ({MISSING})" in browser.contents
    transaction.begin()
    # Refused before anything was written: the index is still ready.
    assert build_store.load(site.portal).state == "ready"
    assert manifest.MANIFEST_KEY not in IAnnotations(site.portal)


@pytest.mark.parametrize("name", READ_RECORD)
def test_action_with_unreadable_records_is_refused(
    site: Site, tmp_path: Any, name: str
) -> None:
    from zope.annotation.interfaces import IAnnotations

    _ready(site)
    IAnnotations(site.portal)[manifest.MANIFEST_KEY]["active"] = "not a number"
    transaction.commit()
    browser = _post_as_writer(site, tmp_path, name)
    assert browser.headers["status"].startswith("200")
    assert f"refused ({BROKEN}" in browser.contents
    transaction.begin()
    assert build_store.load(site.portal).state == "ready"
    assert IAnnotations(site.portal)[manifest.MANIFEST_KEY]["active"] == "not a number"


def test_rollback_that_cannot_read_the_tables_commits_nothing(
    site: Site, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend import shared
    from collective.lancedb.backend.errors import BackendReadError
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings
    from collective.lancedb.indexing.state import ensure_writer_state

    manifest.record_first_build(site.portal)
    manifest.record_switch(site.portal, manifest.allocate_seq(site.portal), now=1.0)
    transaction.commit()
    before = manifest.read(site.portal)
    epoch = ensure_writer_state(site.portal).epoch
    backend = FakeBackend()
    previous = manifest.previous_table(site.portal)
    assert previous is not None
    backend.ensure_table(previous)

    def unreadable(table: Any) -> int:
        raise BackendReadError(table)

    monkeypatch.setattr(backend, "version", unreadable)
    with (
        use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)),
        shared.use_backend(backend),
    ):
        browser = site.post("rollback", confirm="1")
    assert "refused (the tables cannot be read (BackendReadError))" in browser.contents
    transaction.begin()
    assert manifest.read(site.portal) == before
    assert ensure_writer_state(site.portal).published() is None
    assert ensure_writer_state(site.portal).epoch == epoch
