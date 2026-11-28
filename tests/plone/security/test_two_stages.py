"""Both authorization stages through the index, on the fake backend.

The first stage is the prefilter on LanceDB's ACL column (the fake applies
the predicate to its rows); the second is ZCatalog's own ACL and date
indexes on the same query. ``match_calls`` tells which stage removed a
document.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from DateTime import DateTime
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from Products.ZCatalog.ZCatalog import ZCatalog

from collective.lancedb import reasons
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from plone import api

pytestmark = pytest.mark.plone


def published(lance: Any, name: str, *, publish: bool) -> str:
    api.portal.get_tool("portal_workflow").setDefaultChain(
        "simple_publication_workflow"
    )
    uid = lance.doc(name)
    if publish:
        api.content.transition(lance.portal[name], "publish")
        lance.write_row(uid)  # the worker writes the new ACL
    return uid


def set_row_acl(lance: Any, uid: str, acl: tuple[str, ...], generation: int) -> None:
    lance.entrance.backend.apply(
        active_table(lance.portal),
        WriteBatch(
            filter_updates=(
                FilterUpdate(
                    site_id_of(lance.portal),
                    uid,
                    f"{generation:016x}",
                    FilterColumns(acl, None, None),
                ),
            ),
            indexed_at=datetime.now(UTC),
        ),
    )


def anonymous_search(lance: Any) -> list[str]:
    logout()
    try:
        return lance.search(SearchableText="kumquat")
    finally:
        setRoles(lance.portal, TEST_USER_ID, ["Manager"])
        login(lance.portal, TEST_USER_NAME)


def last_acl(lance: Any) -> Any:
    return lance.entrance.backend.match_calls[-1][1].acl


def test_private_body_word_is_not_found_by_anonymous(lance: Any) -> None:
    uid = published(lance, "secret", publish=False)
    lance.match(uid)
    assert anonymous_search(lance) == []
    # Stage one: the anonymous token went to the backend, which dropped the
    # row before returning.
    assert last_acl(lance) == Tokens(("Anonymous",))
    # Stage two: with the row's ACL made public by hand, the catalog still
    # drops the private document.
    set_row_acl(lance, uid, ("Anonymous",), 2)
    assert anonymous_search(lance) == []


def test_revoked_permission_is_removed_at_once(lance: Any) -> None:
    uid = published(lance, "doc", publish=True)
    lance.match(uid)
    assert anonymous_search(lance) == ["doc"]
    api.content.transition(lance.portal["doc"], "retract")
    # The row still carries the old token (no worker yet): the catalog
    # removes the document.
    assert anonymous_search(lance) == []


def test_granted_permission_waits_for_the_worker(lance: Any) -> None:
    uid = published(lance, "doc", publish=False)
    lance.match(uid)
    api.content.transition(lance.portal["doc"], "publish")
    # The catalog allows it now; the row does not carry the token yet.
    assert anonymous_search(lance) == []
    lance.write_row(uid)
    assert anonymous_search(lance) == ["doc"]


def test_unrestricted_call_is_not_prefiltered(lance: Any) -> None:
    uid = published(lance, "doc", publish=False)
    lance.match(uid)
    found = ZCatalog.searchResults(lance.catalog, SearchableText="kumquat")
    assert [brain.getId for brain in found] == ["doc"]
    assert last_acl(lance) is UNRESTRICTED


def test_unreadable_acl_fails_closed(lance: Any) -> None:
    uid = published(lance, "doc", publish=True)
    lance.match(uid)
    found = ZCatalog.searchResults(
        lance.catalog,
        SearchableText="kumquat",
        allowedRolesAndUsers={"not": "Anonymous"},
    )
    assert list(found) == []
    assert lance.declared == [reasons.ACL_UNREADABLE]
    assert lance.entrance.backend.match_calls == []


def test_empty_tokens_never_reach_the_backend(lance: Any) -> None:
    uid = published(lance, "doc", publish=True)
    lance.match(uid)
    found = ZCatalog.searchResults(
        lance.catalog, SearchableText="kumquat", allowedRolesAndUsers=[]
    )
    assert list(found) == []
    assert lance.entrance.backend.match_calls == []
    assert lance.declared == []


def test_expired_document_through_the_candidate_path(lance: Any) -> None:
    uid = published(lance, "doc", publish=True)
    lance.portal["doc"].setExpirationDate(DateTime() - 1)
    lance.portal["doc"].reindexObject()
    authorize = FinalAuthorizer(lance.catalog).authorize
    logout()
    try:
        assert authorize([uid], filters={}) == []
    finally:
        setRoles(lance.portal, TEST_USER_ID, ["Manager"])
        login(lance.portal, TEST_USER_NAME)
    assert [hit.uid for hit in authorize([uid], filters={})] == [uid]
