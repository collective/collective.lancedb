"""The tokens of the current user and the ACL key of the catalog entrances."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from Products.CMFPlone.CatalogTool import CatalogTool
from Products.ZCatalog.Catalog import Catalog
from Products.ZCatalog.ZCatalog import ZCatalog

from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.security.tokens import TokenSourceMissing
from collective.lancedb.security.tokens import principal_tokens
from plone import api

pytestmark = pytest.mark.plone

KEY = "allowedRolesAndUsers"


@pytest.fixture
def portal(integration: Any) -> Any:
    return integration["portal"]


@pytest.fixture
def queries(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    """The queries that reach the catalog's indexes."""
    seen: list[dict[str, Any]] = []
    original = Catalog.search

    def search(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(dict(query))
        return original(self, query, *args, **kwargs)

    monkeypatch.setattr(Catalog, "search", search)
    yield seen


def as_user(portal: Any, kind: str) -> None:
    if kind == "anonymous":
        logout()
        return
    if kind == "member":
        api.user.create(email="m@example.org", username="member", password="secret12")
        login(portal, "member")
    elif kind == "group":
        api.user.create(email="g@example.org", username="grouped", password="secret12")
        api.group.create(groupname="editors-team")
        api.group.add_user(groupname="editors-team", username="grouped")
        login(portal, "grouped")
    elif kind == "manager":
        setRoles(portal, TEST_USER_ID, ["Manager"])
        login(portal, "test-user")


def test_token_source_exists_as_instance_method() -> None:
    method = CatalogTool.__dict__.get("_listAllowedRolesAndUsers")
    assert method is not None
    assert list(inspect.signature(method).parameters) == ["self", "user"]


@pytest.mark.parametrize("kind", ["anonymous", "member", "group", "manager"])
def test_principal_tokens_equal_catalog_tokens(
    portal: Any, queries: list[dict[str, Any]], kind: str
) -> None:
    catalog = api.portal.get_tool("portal_catalog")
    as_user(portal, kind)
    catalog.searchResults(portal_type="Document")
    plone_tokens = queries[-1][KEY]
    tokens = principal_tokens(catalog)
    assert tokens == Tokens(tuple(plone_tokens))
    if kind == "group":
        # Plone lists a group as "user:<group id>".
        assert "user:editors-team" in tokens.values
    if kind == "anonymous":
        assert tokens.values == ("Anonymous",)


@pytest.mark.parametrize("entrance", ["searchResults", "__call__", "search"])
def test_restricted_entrances_put_tokens_in_query(
    portal: Any, queries: list[dict[str, Any]], entrance: str
) -> None:
    catalog = api.portal.get_tool("portal_catalog")
    logout()
    forged = {KEY: ["Manager", "user:admin"]}
    if entrance == "search":
        catalog.search({"portal_type": "Document", **forged})
    else:
        getattr(catalog, entrance)(portal_type="Document", **forged)
    assert queries, "the catalog was not asked"
    assert queries[-1][KEY] == ["Anonymous"]


def test_unrestricted_search_has_no_token_key(
    portal: Any, queries: list[dict[str, Any]]
) -> None:
    catalog = api.portal.get_tool("portal_catalog")
    ZCatalog.searchResults(catalog, portal_type="Document")
    assert queries
    assert KEY not in queries[-1]


def test_missing_or_empty_source_raises(portal: Any) -> None:
    class NoSource:
        pass

    class EmptySource:
        def _listAllowedRolesAndUsers(self, user: Any) -> list[str]:
            return []

    with pytest.raises(TokenSourceMissing):
        principal_tokens(NoSource())
    with pytest.raises(TokenSourceMissing):
        principal_tokens(EmptySource())
