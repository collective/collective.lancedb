"""@@lancedb-status: who may see it, and what it shows."""

from __future__ import annotations

from typing import Any

import pytest
import transaction

from collective.lancedb.backend import shared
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
    ):
        assert f'value="{action}"' in browser.contents
    # Nobody would run these yet: no button.
    for action in ("rebuild_start", "rollback"):
        assert f'value="{action}"' not in browser.contents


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
