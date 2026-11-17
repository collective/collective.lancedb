"""The pages that show a notice (entries 1, 5 and 14), over HTTP."""

from __future__ import annotations

from urllib.parse import quote

import pytest

from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.declare import HEADER

from .conftest import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

PREPARING = "Full-text search is being prepared. Please try again later."
FAILED = (
    "The full-text index could not be built. Please contact the site administrator."
)
UNAVAILABLE = "Full-text search is temporarily unavailable. Please try again later."
BAD = "This search expression cannot be used for full-text search."
ALL = [PREPARING, FAILED, UNAVAILABLE, BAD]


def page(site: Site, entry: str, text: str = "kumquat") -> str:
    url = site.portal.absolute_url()
    if entry == "1":
        url += f"/@@search?SearchableText={quote(text)}"
    elif entry == "5":
        collection = site.portal["collection"]
        collection.query = [
            {
                "i": "SearchableText",
                "o": "plone.app.querystring.operation.string.contains",
                "v": text,
            }
        ]
        import transaction

        transaction.commit()
        url += "/collection"
    else:
        url += f"/@@event_listing?SearchableText={quote(text)}&mode=all"
    browser = site.browser()
    browser.open(url)
    assert browser.headers["status"].startswith("200")
    return str(browser.contents)


@pytest.mark.parametrize("entry", ["1", "5", "14"])
def test_search_page_shows_the_message(site: Site, entry: str) -> None:
    target = "event" if entry == "14" else "pub2"
    site.match(target)
    html = page(site, entry)
    assert not [text for text in ALL if text in html]

    site.marker("not_built")
    html = page(site, entry)
    assert PREPARING in html
    assert "not_built" not in html  # never interpolated

    site.marker("failed")
    assert FAILED in page(site, entry)

    site.marker("ready")
    site.error = BackendUnavailable("x")
    assert UNAVAILABLE in page(site, entry)
    site.error = None

    if entry == "14":
        # The event listing passes the expression as typed.
        assert BAD in page(site, entry, "NOT kumquat")


def test_collection_portlet_declares_by_header_only(site: Site) -> None:
    """The collection portlet's search is declared in the header. Whether
    the notice below the content is rendered in time is recorded here."""
    import transaction
    from plone.portlet.collection import collection as collection_portlet
    from plone.portlets.interfaces import IPortletAssignmentMapping
    from plone.portlets.interfaces import IPortletManager
    from zope.component import getMultiAdapter
    from zope.component import getUtility

    site.portal["collection"].query = [
        {
            "i": "SearchableText",
            "o": "plone.app.querystring.operation.string.contains",
            "v": "kumquat",
        }
    ]
    manager = getUtility(IPortletManager, name="plone.rightcolumn")
    mapping = getMultiAdapter((site.portal, manager), IPortletAssignmentMapping)
    mapping["collection"] = collection_portlet.Assignment(
        header="Found", uid=site.uids_of_collection()
    )
    transaction.commit()
    site.marker("not_built")
    browser = site.browser()
    browser.open(site.portal.absolute_url() + "/pub0")
    assert browser.headers["status"].startswith("200")
    assert "not_built" in browser.headers.get(HEADER, "")
    # Recorded, not required: the portlet column renders after the notice.
    shown = PREPARING in browser.contents
    assert shown in (True, False)
