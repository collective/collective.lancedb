"""The index type: what it provides, what saving does, and how it answers."""

from __future__ import annotations

import logging
from typing import Any

import pytest
import transaction
from BTrees.IIBTree import IIBucket
from plone.app.contenttypes.interfaces import IDocument
from plone.indexer.decorator import indexer
from Products.PluginIndexes.interfaces import ILimitedResultIndex
from Products.PluginIndexes.interfaces import IPluggableIndex
from Products.PluginIndexes.interfaces import IQueryIndex
from Products.ZCatalog.interfaces import IZCatalog
from Products.ZCTextIndex.interfaces import IZCTextIndex
from ZODB.POSException import ConflictError
from ZODB.POSException import ReadConflictError
from zope.component import getGlobalSiteManager

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import index as index_module
from collective.lancedb.catalog.index import LanceTextIndex
from collective.lancedb.catalog.interfaces import ILanceTextIndex
from collective.lancedb.security.acl import index_predicate
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of
from collective.lancedb.text.fulltext import INCOMPLETE

from .conftest import Lance

pytestmark = pytest.mark.plone


def index_of(lance: Lance) -> Any:
    return lance.catalog._catalog.getIndex("SearchableText")


def apply(lance: Lance, **query: Any) -> Any:
    query.setdefault("allowedRolesAndUsers", ["Manager", "Anonymous"])
    return index_of(lance)._apply_index(query)


def test_provides_only_the_intended_interfaces() -> None:
    index = LanceTextIndex("SearchableText")
    assert ILanceTextIndex.providedBy(index)
    assert IPluggableIndex.providedBy(index)
    assert ILimitedResultIndex.providedBy(index)
    assert not IQueryIndex.providedBy(index)
    assert not IZCTextIndex.providedBy(index)
    assert not hasattr(LanceTextIndex, "query_index")


def test_save_does_not_touch_the_index(lance: Lance) -> None:
    transaction.savepoint(optimistic=True)
    index = lance.catalog.Indexes["SearchableText"]
    assert not index._p_changed
    lance.doc("d0")
    lance.portal["d0"].reindexObject()
    assert not index._p_changed


def test_save_does_not_call_the_text_indexer(lance: Lance) -> None:
    calls: list[Any] = []

    @indexer(IDocument)
    def counted(obj: Any) -> str:
        calls.append(obj)
        return "text"

    registry = getGlobalSiteManager()
    registry.registerAdapter(counted, (IDocument, IZCatalog), name="SearchableText")
    try:
        lance.doc("d0")
        lance.portal["d0"].reindexObject()
        transaction.savepoint(optimistic=True)
    finally:
        registry.unregisterAdapter(
            counted, (IDocument, IZCatalog), name="SearchableText"
        )
    assert calls == []

    class Spy:
        def __getattr__(self, name: str) -> Any:
            calls.append(name)
            raise AttributeError(name)

    assert LanceTextIndex("SearchableText").index_object(1, Spy()) == 0
    assert calls == []


def test_return_shape(lance: Lance) -> None:
    assert index_of(lance)._apply_index({"portal_type": "Document"}) is None
    result = apply(lance, SearchableText="kumquat")
    bucket, used = result
    assert isinstance(bucket, IIBucket)
    assert used == ("SearchableText",)
    assert len(result) == 2


INPUTS: list[tuple[Any, str | None, bool]] = [
    # value, reason declared, matched
    ("", None, False),
    ("   ", None, False),
    ([], None, False),
    ({"query": []}, None, False),
    ({}, None, False),
    (None, reasons.PARSE_ERROR, False),
    (3, reasons.PARSE_ERROR, False),
    ({"query": None}, reasons.PARSE_ERROR, False),
    ({"query": ["kumquat", 1]}, reasons.PARSE_ERROR, False),
    ({"query": "kumquat", "operator": "and"}, reasons.PARSE_ERROR, False),
    ("kumquat", None, True),
    (["kumquat", "plum"], None, True),
    ({"query": "kumquat"}, None, True),
]


@pytest.mark.parametrize(("value", "reason", "matched"), INPUTS, ids=repr)
def test_input_table(
    lance: Lance, value: Any, reason: str | None, matched: bool
) -> None:
    uid = lance.doc("d0")
    lance.match(uid)
    bucket, _ = apply(lance, SearchableText=value)
    assert (len(bucket) == 1) is matched
    assert lance.declared == ([reason] if reason else [])


def test_unknown_uid_is_dropped(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.write_row("not-in-the-catalog", acl=("Manager",))
    lance.match("not-in-the-catalog", uid)
    assert lance.search(SearchableText="kumquat") == ["d0"]
    bucket, _ = apply(lance, SearchableText="kumquat")
    rid = lance.catalog.getrid(lance.catalog(UID=uid)[0].getPath())
    assert list(bucket.keys()) == [rid]


def test_bucket_values_and_rid_order(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    uids = [lance.doc(f"d{i}") for i in range(4)]
    order = [uids[2], uids[0], uids[3], uids[1]]
    lance.match(*order)
    updates: list[list[tuple[int, int]]] = []

    class SpyBucket(IIBucket):  # type: ignore[misc]
        def update(self, items: Any) -> None:
            updates.append(list(items))
            super().update(items)

    monkeypatch.setattr(index_module, "IIBucket", SpyBucket)
    bucket, _ = apply(lance, SearchableText="kumquat")
    rid = {
        uid: lance.catalog.getrid(lance.catalog(UID=uid)[0].getPath()) for uid in uids
    }
    assert dict(bucket.items()) == {
        rid[uid]: 4 - rank for rank, uid in enumerate(order)
    }
    (inserted,) = updates
    assert [r for r, _ in inserted] == sorted(rid.values())


@pytest.mark.parametrize("text", ["kumquat AND", '"kumquat', "a OR NOT b", "*"])
def test_never_raises_parse_error(lance: Lance, text: str) -> None:
    from plone.app.vocabularies.catalog import CatalogVocabulary

    uid = lance.doc("d0")
    lance.doc("d1")
    lance.match(uid)
    assert lance.search(SearchableText=text, portal_type="Document") == []
    assert lance.declared and lance.declared[-1] in reasons.SYNTAX
    # The vocabulary drops SearchableText on a parse error and lists every
    # document: it must not get the chance.
    vocabulary = CatalogVocabulary.fromItems(
        {"SearchableText": text, "portal_type": "Document"}, lance.portal
    )
    assert list(vocabulary.brains) == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (BackendReadError("x"), reasons.LANCE_ERROR),
        (TableMissing("x"), reasons.LANCE_UNAVAILABLE),
        (BackendUnavailable("x"), reasons.LANCE_UNAVAILABLE),
        (RuntimeError("x"), reasons.LANCE_ERROR),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v,
)
def test_backend_error_gives_empty_and_reason(
    lance: Lance, caplog: pytest.LogCaptureFixture, error: Exception, reason: str
) -> None:
    uid = lance.doc("d0")
    lance.entrance.backend.script_matches(
        active_table(lance.portal), [uid], error=error
    )
    with caplog.at_level(logging.DEBUG):
        assert lance.search(SearchableText="kumquat secretword") == []
    assert lance.declared == [reason]
    assert "secretword" not in caplog.text
    assert uid not in caplog.text


@pytest.mark.parametrize(
    "error",
    # A read error of the backend, and an error the index has no reason of
    # its own for: each is logged where it is caught.
    [BackendReadError("MARK /plone/secret"), RuntimeError("MARK /plone/secret")],
    ids=lambda v: type(v).__name__,
)
def test_a_lance_error_is_logged_by_its_type_and_counted(
    lance: Lance, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    from collective.lancedb.backend.shared import use_backend
    from collective.lancedb.declare import counts
    from collective.lancedb.maintenance.status import collect_status

    uid = lance.doc("d0")
    lance.entrance.backend.script_matches(
        active_table(lance.portal), [uid], error=error
    )
    before = counts().get(reasons.LANCE_ERROR, 0)
    with caplog.at_level(logging.WARNING, logger=index_module.__name__):
        assert lance.search(SearchableText="kumquat") == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == index_module.__name__
    ]
    # The type of the error, never its message.
    assert warnings == [f"full-text search failed ({type(error).__name__})"]
    assert "MARK" not in caplog.text
    assert counts()[reasons.LANCE_ERROR] == before + 1
    # The status page shows the count of this process (reading the fake
    # backend: the process's shared one is never opened here).
    with use_backend(lance.entrance.backend):
        reason_counts = collect_status(lance.portal).values["reason_counts"]
    assert reason_counts[reasons.LANCE_ERROR] == before + 1


@pytest.mark.parametrize("conflict", [ConflictError, ReadConflictError])
@pytest.mark.parametrize("where", ["marker", "uid_index", "backend"])
def test_conflict_error_is_not_swallowed(
    lance: Lance, monkeypatch: pytest.MonkeyPatch, conflict: type, where: str
) -> None:
    uid = lance.doc("d0")
    lance.match(uid)

    def raise_conflict(*args: Any, **kwargs: Any) -> Any:
        raise conflict()

    if where == "marker":
        monkeypatch.setattr(build_store, "load", raise_conflict)
    elif where == "uid_index":
        monkeypatch.setattr(index_module, "_zcatalog", raise_conflict)
    else:
        lance.entrance.backend.script_matches(
            active_table(lance.portal), [uid], error=conflict()
        )
    with pytest.raises(conflict):
        apply(lance, SearchableText="kumquat")


def test_empty_tokens_do_not_call_the_backend(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.match(uid)
    bucket, _ = apply(lance, SearchableText="kumquat", allowedRolesAndUsers=[])
    assert len(bucket) == 0
    assert lance.entrance.backend.match_calls == []
    assert lance.declared == []


def test_index_never_builds_a_predicate_itself(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.match(uid)
    apply(lance, SearchableText="kumquat", allowedRolesAndUsers=["Anonymous", "x"])
    ((table, predicate, _node),) = lance.entrance.backend.match_calls
    assert table == active_table(lance.portal)
    assert predicate == index_predicate(
        site_id_of(lance.portal), Tokens(("Anonymous", "x"))
    )


def test_unrestricted_query_is_not_prefiltered(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.match(uid)
    index_of(lance)._apply_index({"SearchableText": "kumquat"})
    ((_table, predicate, _node),) = lance.entrance.backend.match_calls
    from collective.lancedb.backend.predicate import UNRESTRICTED

    assert predicate.acl is UNRESTRICTED


def test_incomplete_gives_empty_and_reason(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.entrance.backend.script_matches(
        active_table(lance.portal), [uid], reason=INCOMPLETE
    )
    assert lance.search(SearchableText="kumquat") == []
    assert lance.declared == [INCOMPLETE]


def test_stale_answer_is_given_with_a_notice(lance: Lance) -> None:
    uid = lance.doc("d0")
    lance.match(uid)
    lance.entrance.freshness = "stale"
    assert lance.search(SearchableText="kumquat") == ["d0"]
    assert lance.declared == [reasons.STALE_INDEX]


def test_gate_reason_gives_empty_and_reason(lance: Lance) -> None:
    from collective.lancedb.catalog.build_state import BUILDING

    from .conftest import set_marker

    uid = lance.doc("d0")
    lance.match(uid)
    set_marker(lance.portal, BUILDING)
    assert lance.search(SearchableText="kumquat") == []
    assert lance.declared == [reasons.NOT_BUILT]
    assert lance.entrance.backend.match_calls == []


def test_two_sites_read_their_own_tables(lance: Lance, integration: Any) -> None:
    from plone.app.testing import SITE_OWNER_NAME
    from plone.app.testing import login
    from Products.CMFPlone.factory import addPloneSite
    from zope.component.hooks import getSite
    from zope.component.hooks import setSite

    from collective.lancedb.catalog.build_state import READY

    from .conftest import set_marker

    app = integration["app"]
    previous = getSite()
    login(app, SITE_OWNER_NAME)
    other = addPloneSite(app, "other", setup_content=False)
    setSite(previous)
    catalog = other.portal_catalog
    catalog.delIndex("SearchableText")
    catalog.addIndex("SearchableText", LanceTextIndex("SearchableText"))
    set_marker(other, READY, table_created=True)
    # The site's body versions: without them no row could be used.
    from collective.lancedb.indexing.outbox import ensure_outbox

    ensure_outbox(other)
    lance.entrance.backend.ensure_table(active_table(other))
    lance.portal.portal_catalog.searchResults(SearchableText="kumquat")
    catalog.searchResults(SearchableText="kumquat")
    assert [site_id_of(site) for site in lance.entrance.calls] == ["/plone", "/other"]
    tables = [call[0] for call in lance.entrance.backend.match_calls]
    assert tables == [active_table(lance.portal), active_table(other)]
    # The other site's marker is its own.
    set_marker(other, "building")
    lance.declared.clear()
    catalog.searchResults(SearchableText="kumquat")
    assert lance.declared == [reasons.NOT_BUILT]
    assert getSite() is previous


def test_subsite_resolves_the_portal(lance: Lance) -> None:
    from five.localsitemanager import make_objectmanager_site
    from zope.component.hooks import getSite
    from zope.component.hooks import setSite

    from plone import api

    folder = api.content.create(lance.portal, "Folder", id="sub", title="sub")
    make_objectmanager_site(folder)
    uid = lance.doc("d0")
    lance.match(uid)
    previous = getSite()
    setSite(folder)
    try:
        found = folder.portal_catalog.searchResults(SearchableText="kumquat")
    finally:
        setSite(previous)
    assert [brain.getId for brain in found] == ["d0"]
    assert lance.entrance.calls == [lance.portal]
