"""may_view: whether the user may view the document of a brain, checked on
the document itself; None when that cannot be told."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from Acquisition import aq_base
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from ZODB.POSException import ConflictError

from collective.lancedb.security import view
from collective.lancedb.security.view import may_view
from plone import api

pytestmark = pytest.mark.plone

VIEW = "View"


@pytest.fixture
def site(integration: Any) -> Any:
    portal = integration["portal"]
    setRoles(portal, TEST_USER_ID, ["Manager"])
    login(portal, TEST_USER_NAME)
    api.portal.get_tool("portal_workflow").setDefaultChain(
        "simple_publication_workflow"
    )
    for name in ("open", "closed"):
        doc = api.content.create(portal, "Document", id=name, title=name)
        api.content.transition(doc, "publish")
    api.user.create(email="m@example.org", username="member", password="secret12")
    api.user.create(email="g@example.org", username="granted", password="secret12")
    api.user.grant_roles(username="granted", obj=portal["closed"], roles=["Reader"])
    # View taken away, Access contents information kept: still listed. A
    # Reader of this document alone may view it.
    portal["closed"].manage_permission(
        VIEW, ["Manager", "Site Administrator", "Reader"], acquire=False
    )
    return portal


def brain_of(portal: Any, name: str) -> Any:
    found = portal.portal_catalog.unrestrictedSearchResults(getId=name)
    assert len(found) == 1
    return found[0]


def as_user(portal: Any, user: str | None) -> None:
    if user is None:
        logout()
    else:
        login(portal, user)


@pytest.mark.parametrize("user", [None, "member"])
def test_a_document_without_view_is_not_viewable(site: Any, user: str | None) -> None:
    closed = brain_of(site, "closed")
    opened = brain_of(site, "open")
    as_user(site, user)
    assert may_view(closed) is False
    assert may_view(opened) is True


def test_view_granted_on_the_document_itself_is_seen(site: Any) -> None:
    # A local role on that document only: the check is made on it, not on
    # the site.
    closed = brain_of(site, "closed")
    as_user(site, "granted")
    assert may_view(closed) is True
    as_user(site, "member")
    assert may_view(closed) is False


def test_an_object_that_cannot_be_resolved_cannot_be_told(
    site: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain = brain_of(site, "open")
    monkeypatch.setattr(
        type(aq_base(brain)), "_unrestrictedGetObject", lambda self: None
    )
    assert may_view(brain) is None


def test_another_object_at_the_path_cannot_be_told(
    site: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path resolves to another object (one acquired by the same id):
    # its permissions say nothing of the document.
    brain = brain_of(site, "closed")
    other = site["open"]
    monkeypatch.setattr(
        type(aq_base(brain)), "_unrestrictedGetObject", lambda self: other
    )
    assert may_view(brain) is None


@pytest.mark.parametrize("where", ["resolve", "check"])
def test_a_failing_check_cannot_be_told(
    site: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    brain = brain_of(site, "open")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("broken")

    if where == "resolve":
        monkeypatch.setattr(type(aq_base(brain)), "_unrestrictedGetObject", fail)
    else:
        monkeypatch.setattr(view, "_check", fail)
    assert may_view(brain) is None


@pytest.mark.parametrize("where", ["resolve", "check"])
def test_a_conflict_goes_up(
    site: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    brain = brain_of(site, "open")

    def conflict(*args: Any, **kwargs: Any) -> Any:
        raise ConflictError()

    if where == "resolve":
        monkeypatch.setattr(type(aq_base(brain)), "_unrestrictedGetObject", conflict)
    else:
        monkeypatch.setattr(view, "_check", conflict)
    with pytest.raises(ConflictError):
        may_view(brain)


def test_a_failing_check_is_logged_by_its_type_only(
    site: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Snippets that keep vanishing must have a visible cause; the object's
    # path or title never goes to the log.
    brain = brain_of(site, "open")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("/plone/open secret")

    monkeypatch.setattr(view, "_check", fail)
    with caplog.at_level(logging.WARNING, logger=view.__name__):
        assert may_view(brain) is None
    records = [r for r in caplog.records if r.name == view.__name__]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "RuntimeError" in message
    assert "/plone/open" not in message and "secret" not in message
    assert records[0].exc_info is None
