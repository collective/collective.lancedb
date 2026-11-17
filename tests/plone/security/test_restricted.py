"""Publication dates on restricted searches, and the final authorization."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from DateTime import DateTime
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from Products.PluginIndexes.DateRangeIndex.DateRangeIndex import DateRangeIndex

from collective.lancedb.security import authorizer
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.composite import composite_hides_acl
from collective.lancedb.security.restricted import restricted_search
from plone import api

pytestmark = pytest.mark.plone

INACTIVE = "Access inactive portal content"


class Site:
    def __init__(self, portal: Any) -> None:
        self.portal = portal
        self.catalog = api.portal.get_tool("portal_catalog")
        setRoles(portal, TEST_USER_ID, ["Manager"])
        login(portal, TEST_USER_NAME)
        # The test fixture has no workflow; private and published need one.
        api.portal.get_tool("portal_workflow").setDefaultChain(
            "simple_publication_workflow"
        )
        self.folder = api.content.create(portal, "Folder", id="folder", title="F")
        self.uids: dict[str, str] = {}
        now = DateTime()
        for container, prefix in ((portal, ""), (self.folder, "in-")):
            self.doc(container, prefix + "public", published=True)
            self.doc(container, prefix + "future", published=True, effective=now + 2)
            self.doc(container, prefix + "expired", published=True, expires=now - 2)
            self.doc(container, prefix + "private", published=False)
        api.content.transition(self.folder, "publish")
        # A user who may see inactive content in the folder only.
        self.folder.manage_permission(INACTIVE, ["Manager", "Reader"], acquire=True)
        api.user.create(email="r@example.org", username="reader", password="secret12")
        api.user.grant_roles(username="reader", obj=self.folder, roles=["Reader"])
        api.user.create(email="m@example.org", username="member", password="secret12")
        self.folder.reindexObjectSecurity()

    def doc(
        self,
        container: Any,
        name: str,
        *,
        published: bool,
        effective: Any = None,
        expires: Any = None,
    ) -> None:
        doc = api.content.create(container, "Document", id=name, title=name)
        if published:
            api.content.transition(doc, "publish")
        if effective is not None:
            doc.setEffectiveDate(effective)
        if expires is not None:
            doc.setExpirationDate(expires)
        doc.reindexObject()
        self.uids[name] = doc.UID()

    def as_user(self, kind: str) -> None:
        if kind == "anonymous":
            logout()
        elif kind == "owner":
            setRoles(self.portal, TEST_USER_ID, ["Member"])
            login(self.portal, TEST_USER_NAME)
        elif kind == "manager":
            setRoles(self.portal, TEST_USER_ID, ["Manager"])
            login(self.portal, TEST_USER_NAME)
        else:
            login(self.portal, kind)

    def names(self, brains: list[Any]) -> list[str]:
        by_uid = {uid: name for name, uid in self.uids.items()}
        return sorted(by_uid[b.UID] for b in brains if b.UID in by_uid)


@pytest.fixture
def site(integration: Any) -> Site:
    return Site(integration["portal"])


USERS = ["anonymous", "member", "owner", "manager", "reader"]
QUERIES: list[dict[str, Any]] = [
    {"portal_type": "Document"},
    {"portal_type": "Document", "path": "/plone/folder"},
    {"portal_type": "Document", "sort_on": "id"},
]


@pytest.mark.parametrize("user", USERS)
@pytest.mark.parametrize("query", QUERIES, ids=["all", "folder", "sorted"])
def test_restricted_search_equals_search_results(
    site: Site, user: str, query: dict[str, Any]
) -> None:
    site.as_user(user)
    expected = site.names(list(site.catalog.searchResults(**query)))
    assert site.names(restricted_search(site.catalog, **dict(query))) == expected


def test_the_fixture_has_inactive_content_to_hide(site: Site) -> None:
    site.as_user("anonymous")
    names = site.names(restricted_search(site.catalog, portal_type="Document"))
    assert names == ["in-public", "public"]
    site.as_user("reader")
    folder = site.names(
        restricted_search(site.catalog, portal_type="Document", path="/plone/folder")
    )
    assert "in-expired" in folder and "in-future" in folder


@pytest.fixture
def date_queries(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """The result sets the date index is asked with."""
    seen: list[Any] = []
    original = DateRangeIndex.query_index

    def query_index(self: Any, record: Any, resultset: Any = None) -> Any:
        seen.append(resultset)
        return original(self, record, resultset=resultset)

    monkeypatch.setattr(DateRangeIndex, "query_index", query_index)
    yield seen


def test_restricted_search_never_asks_date_index_for_everything(
    site: Site, date_queries: list[Any]
) -> None:
    site.as_user("anonymous")
    restricted_search(site.catalog, portal_type="Document")
    restricted_search(site.catalog, portal_type="Document", sort_on="id")
    assert date_queries, "the dates were not checked"
    assert all(resultset is not None for resultset in date_queries)


def test_show_inactive_from_caller_is_refused(site: Site) -> None:
    for value in (True, False):
        with pytest.raises(ValueError):
            restricted_search(site.catalog, show_inactive=value)


def test_caller_effective_range_is_dropped(site: Site) -> None:
    # Published yesterday: active now, not ten days ago.
    site.doc(site.portal, "recent", published=True, effective=DateTime() - 1)
    site.as_user("anonymous")
    expected = site.names(restricted_search(site.catalog, portal_type="Document"))
    for moment in (DateTime() - 10, DateTime() + 10):
        found = restricted_search(
            site.catalog, portal_type="Document", effectiveRange=moment
        )
        assert site.names(found) == expected
    assert "recent" in expected


def test_missing_date_index_returns_nothing(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    site.catalog.delIndex("effectiveRange")
    site.as_user("anonymous")
    with caplog.at_level(logging.ERROR):
        assert restricted_search(site.catalog, portal_type="Document") == []
    assert "effectiveRange" in caplog.text
    site.as_user("manager")
    assert site.names(restricted_search(site.catalog, portal_type="Document"))


def test_candidate_without_date_entry_is_dropped(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    index = site.catalog.Indexes["effectiveRange"]
    brain = site.catalog.unrestrictedSearchResults(UID=site.uids["public"])[0]
    index.unindex_object(brain.getRID())
    site.as_user("anonymous")
    with caplog.at_level(logging.WARNING):
        names = site.names(restricted_search(site.catalog, portal_type="Document"))
    assert names == ["in-public"]
    assert site.uids["public"] not in caplog.text


def test_allow_inactive_failure_checks_dates(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.as_user("manager")

    def broken(query: Any) -> bool:
        raise RuntimeError("broken")

    monkeypatch.setattr(site.catalog, "allow_inactive", broken, raising=False)
    names = site.names(restricted_search(site.catalog, portal_type="Document"))
    assert "expired" not in names and "future" not in names
    assert "public" in names and "private" in names


def test_final_authorizer_drops_unreturned_uids(site: Site) -> None:
    site.as_user("anonymous")
    order = ["private", "in-public", "missing", "expired", "public", "future"]
    uids = [site.uids.get(name, "no-such-uid") for name in order]
    hits = FinalAuthorizer(site.catalog).authorize(uids, filters={})
    assert [hit.uid for hit in hits] == [site.uids["in-public"], site.uids["public"]]
    assert all(hit.uid == hit.brain.UID for hit in hits)


def test_final_authorizer_applies_filters(site: Site) -> None:
    site.as_user("manager")
    uids = [*site.uids.values(), site.folder.UID()]
    authorize = FinalAuthorizer(site.catalog).authorize
    folder_only = authorize(
        uids, filters={"path": {"query": "/plone/folder", "depth": 1}}
    )
    assert {h.uid for h in folder_only} == {
        uid for name, uid in site.uids.items() if name.startswith("in-")
    }
    folders = authorize(uids, filters={"portal_type": "Folder"})
    assert [h.uid for h in folders] == [site.folder.UID()]
    private = authorize(uids, filters={"review_state": "private"})
    assert {h.uid for h in private} == {
        site.uids["private"],
        site.uids["in-private"],
    }


def test_final_authorizer_chunks(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    site.as_user("anonymous")
    uids = list(site.uids.values()) + [f"none-{i}" for i in range(7)]
    whole = FinalAuthorizer(site.catalog).authorize(uids, filters={})
    calls: list[int] = []
    original = authorizer.restricted_search

    def counted(catalog: Any, **kw: Any) -> list[Any]:
        calls.append(len(kw["UID"]))
        return original(catalog, **kw)

    monkeypatch.setattr(authorizer, "AUTH_CHUNK", 3)
    monkeypatch.setattr(authorizer, "restricted_search", counted)
    chunked = FinalAuthorizer(site.catalog).authorize(uids, filters={})
    assert [h.uid for h in chunked] == [h.uid for h in whole]
    assert max(calls) == 3 and len(calls) > 1


def test_composite_index_hides_acl(site: Site) -> None:
    from Products.PluginIndexes.CompositeIndex.CompositeIndex import CompositeIndex

    assert not composite_hides_acl(site.catalog)
    composite = CompositeIndex(
        "acl_and_type",
        extra=[
            {
                "id": "allowedRolesAndUsers",
                "meta_type": "KeywordIndex",
                "attributes": ["allowedRolesAndUsers"],
            },
            {
                "id": "portal_type",
                "meta_type": "FieldIndex",
                "attributes": ["portal_type"],
            },
        ],
    )
    site.catalog.addIndex("acl_and_type", composite)
    site.catalog.manage_reindexIndex(ids=["acl_and_type"])
    assert composite_hides_acl(site.catalog)
    site.as_user("anonymous")
    names = site.names(restricted_search(site.catalog, portal_type="Document"))
    assert names == ["in-public", "public"]
