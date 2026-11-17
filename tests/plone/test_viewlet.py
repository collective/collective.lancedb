"""The page's notice: one fixed message chosen by the kind of reason."""

from __future__ import annotations

from typing import Any

import pytest
from zope.component import queryMultiAdapter
from zope.globalrequest import getRequest
from zope.globalrequest import setRequest
from zope.interface import alsoProvides
from zope.interface import noLongerProvides
from zope.viewlet.interfaces import IViewletManager

from collective.lancedb.browser.viewlets import message_for
from collective.lancedb.declare import declare
from collective.lancedb.interfaces import ICollectiveLancedbLayer

pytestmark = pytest.mark.plone

PREPARING = "Full-text search is being prepared. Please try again later."
FAILED = (
    "The full-text index could not be built. Please contact the site administrator."
)
UNAVAILABLE = "Full-text search is temporarily unavailable. Please try again later."
BAD = "This search expression cannot be used for full-text search."

MESSAGES: list[tuple[tuple[str, ...], str | None]] = [
    ((), None),
    (("not_built",), PREPARING),
    (("building",), UNAVAILABLE),
    (("build_failed",), FAILED),
    (("store_misconfigured",), UNAVAILABLE),
    (("lance_unavailable",), UNAVAILABLE),
    (("role_none",), UNAVAILABLE),
    (("incomplete",), UNAVAILABLE),
    (("parse_error",), BAD),
    (("unsupported_syntax",), BAD),
    (("acl_unreadable",), None),
    (("stale_index",), None),
    (("parse_error", "lance_error"), UNAVAILABLE),
    (("parse_error", "not_built", "build_failed"), PREPARING),
    (("acl_unreadable", "parse_error"), None),
    (("stale_index", "parse_error"), BAD),
]


@pytest.mark.parametrize(("found", "text"), MESSAGES, ids=repr)
def test_message_for_reasons(found: tuple[str, ...], text: str | None) -> None:
    message = message_for(found)
    if text is None:
        assert message is None
    else:
        assert message is not None
        assert message.default == text


def render(integration: Any) -> str:
    portal = integration["portal"]
    request = integration["request"]
    alsoProvides(request, ICollectiveLancedbLayer)
    view = portal.restrictedTraverse("@@view")
    manager = queryMultiAdapter(
        (portal, request, view), IViewletManager, name="plone.belowcontent"
    )
    manager.update()
    return str(manager.render())


@pytest.fixture
def request_(integration: Any) -> Any:
    previous = getRequest()
    setRequest(integration["request"])
    yield integration["request"]
    setRequest(previous)


def test_viewlet_renders_nothing_without_reasons(
    integration: Any, request_: Any
) -> None:
    assert PREPARING not in render(integration)
    assert "portalMessage" not in render(integration)


def test_viewlet_shows_the_fixed_message(integration: Any, request_: Any) -> None:
    declare("not_built")
    html = render(integration)
    assert PREPARING in html
    # The reason itself is never shown.
    assert "not_built" not in html


def test_viewlet_is_bound_to_the_layer(integration: Any, request_: Any) -> None:
    declare("not_built")
    portal = integration["portal"]
    request = integration["request"]
    # A site without the profile: its requests do not carry the layer.
    noLongerProvides(request, ICollectiveLancedbLayer)
    view = portal.restrictedTraverse("@@view")
    manager = queryMultiAdapter(
        (portal, request, view), IViewletManager, name="plone.belowcontent"
    )
    manager.update()
    assert PREPARING not in str(manager.render())


def test_japanese_translation_has_every_message() -> None:
    import re
    from pathlib import Path

    import collective.lancedb
    from collective.lancedb.browser import viewlets

    po = Path(collective.lancedb.__file__).parent / "locales/ja/LC_MESSAGES"
    text = (po / "collective.lancedb.po").read_text(encoding="utf-8")
    entries = dict(re.findall(r'msgid "([^"]+)"\nmsgstr "([^"]*)"', text))
    for message in (
        viewlets.PREPARING,
        viewlets.BUILD_FAILED,
        viewlets.UNAVAILABLE,
        viewlets.BAD_EXPRESSION,
    ):
        assert entries.get(str(message)), str(message)
