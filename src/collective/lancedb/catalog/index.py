"""The catalog index that replaces ``SearchableText``.

It keeps nothing in the ZODB but itself: saving a document neither reads
nor writes anything here (the worker writes the text to LanceDB). A search
asks LanceDB, through the search gate, for every row that matches the
query and the ACL tokens Plone put into the same query, and returns the
catalog's record ids.

It provides ``IPluggableIndex`` and ``ILimitedResultIndex`` but not
``IQueryIndex``: with ``IQueryIndex`` the catalog would hand it an
``IndexQuery`` of its own key only, and the ACL tokens would never reach
LanceDB. It answers with an empty set or a complete one, never a partial
set, and it never raises a parse error: Plone would drop the key and list
every document instead.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from AccessControl.class_init import InitializeClass
from AccessControl.Permissions import manage_zcatalog_indexes
from AccessControl.SecurityInfo import ClassSecurityInfo
from Acquisition import Implicit
from Acquisition import aq_chain
from Acquisition import aq_inner
from Acquisition import aq_parent
from App.special_dtml import DTMLFile
from BTrees.IIBTree import IIBucket
from OFS.SimpleItem import SimpleItem
from Persistence import Persistent
from Products.PluginIndexes.interfaces import ILimitedResultIndex
from Products.PluginIndexes.interfaces import IPluggableIndex
from Products.ZCatalog.interfaces import IZCatalog
from Products.ZCatalog.query import IndexQuery
from ZODB.POSException import ConflictError
from zope.interface import implementer

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.catalog.gate import search_gate
from collective.lancedb.catalog.interfaces import ILanceTextIndex
from collective.lancedb.catalog.site import portal_of
from collective.lancedb.declare import declare
from collective.lancedb.search.explain import collector_for
from collective.lancedb.security.acl import NO_TOKENS
from collective.lancedb.security.acl import AclUnreadable
from collective.lancedb.security.acl import index_predicate
from collective.lancedb.security.acl import read_tokens
from collective.lancedb.security.current import VersionsUnreadable
from collective.lancedb.security.current import current_versions
from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.text.syntax import parse_catalog_text

logger = logging.getLogger(__name__)

META_TYPE = "LanceTextIndex"
SOURCE_NAME = "SearchableText"
UID_INDEX = "UID"
#: The ranking the site's search page may ask for (``lancedb_mode``).
HYBRID = "hybrid"


@implementer(ILanceTextIndex, IPluggableIndex, ILimitedResultIndex)
class LanceTextIndex(Persistent, Implicit, SimpleItem):
    meta_type = META_TYPE
    operators = ("and", "or")
    useOperator = "or"
    query_options = ("query", "lancedb_mode")

    security = ClassSecurityInfo()
    security.declareObjectProtected(manage_zcatalog_indexes)

    def __init__(self, id: str, extra: Any = None, caller: Any = None) -> None:
        self.id = id

    # -- saving: nothing is read, nothing is written ------------------------

    def index_object(self, documentId: int, obj: Any, threshold: Any = None) -> int:
        # Reading an attribute would run the text indexer on every save.
        return 0

    def unindex_object(self, documentId: int) -> None:
        return None

    def clear(self) -> None:
        return None

    def indexSize(self) -> int:
        return 0

    def numObjects(self) -> int:
        return 0

    def getEntryForObject(self, documentId: int, default: Any = None) -> Any:
        return default

    def uniqueValues(self, name: Any = None, withLengths: int = 0) -> Any:
        raise NotImplementedError

    def getIndexSourceNames(self) -> tuple[str, ...]:
        return (SOURCE_NAME,)

    def getIndexQueryNames(self) -> tuple[str, ...]:
        return (self.id,)

    # -- searching ----------------------------------------------------------

    def _apply_index(
        self, request: Mapping[str, Any], resultset: Any = None
    ) -> tuple[IIBucket, tuple[str, ...]] | None:
        """``None`` without this index's key; otherwise ``(bucket, (id,))``
        where the bucket is empty or the complete answer."""
        try:
            record = IndexQuery(request, self.id, self.query_options)
        except ValueError:
            return self._refuse(reasons.PARSE_ERROR)
        if record.keys is None:
            return None
        try:
            return self._search(
                request, record.keys, getattr(record, "lancedb_mode", None)
            )
        except ConflictError:
            # Left to the transaction's retry: swallowing it would answer
            # "no match" for a request that should have been retried.
            raise
        except Exception as exc:
            logger.warning("full-text search failed (%s)", type(exc).__name__)
            return self._refuse(reasons.LANCE_ERROR)

    def _search(
        self, request: Mapping[str, Any], keys: Any, mode: Any = None
    ) -> tuple[IIBucket, tuple[str, ...]]:
        try:
            acl = read_tokens(request)
        except AclUnreadable:
            return self._refuse(reasons.ACL_UNREADABLE)
        if acl is NO_TOKENS:
            return self._empty()
        if not all(isinstance(key, str) for key in keys):
            return self._refuse(reasons.PARSE_ERROR)
        parsed = parse_catalog_text(" ".join(keys))
        if parsed.empty:
            return self._empty()
        if parsed.reason is not None:
            return self._refuse(parsed.reason)
        assert parsed.node is not None
        catalog = aq_parent(aq_inner(self))
        gate = search_gate(portal_of(catalog))
        if gate.reason is not None:
            return self._refuse(gate.reason)
        if gate.empty or gate.handle is None:
            return self._empty()
        handle = gate.handle
        # Read in this request's snapshot; an unreadable version store ends
        # in the refusal of any unexpected error (no partial answer).
        current = current_versions(portal_of(catalog))
        collector = collector_for(portal_of(catalog))
        try:
            result = handle.backend.match_uids(
                handle.table,
                index_predicate(handle.site_id, acl),  # type: ignore[arg-type]
                parsed.node,
                current=current,
                # Only an explanation keeps what decided each rank.
                with_scores=collector is not None,
            )
        except ConflictError:
            raise
        except BackendError as exc:
            logger.warning("full-text search failed (%s)", type(exc).__name__)
            return self._refuse(reasons.reason_for_error(exc))
        if not result.complete:
            return self._refuse(result.reason or reasons.INCOMPLETE)
        first: tuple[str, ...] = ()
        ranked: Any = None
        fallback: str | None = None
        if mode == HYBRID and _may_rank_hybrid(request, acl, portal_of(catalog)):
            from collective.lancedb.search.rerank import reranker_for
            from collective.lancedb.vector.service import count_site_search
            from collective.lancedb.vector.service import site_ranked_hits

            try:
                ranked, fallback = site_ranked_hits(
                    handle,
                    _zcatalog(catalog),
                    portal_of(catalog),
                    request,
                    parsed.node,
                    acl,  # type: ignore[arg-type]
                    result,
                    current,
                    # The words as the catalog was given them; an
                    # explanation may leave the hook out.
                    rerank=reranker_for(
                        portal_of(catalog),
                        " ".join(keys),
                        enabled=collector is None or collector.rerank,
                    ),
                )
            except (ConflictError, VersionsUnreadable):
                # A retry, or a body that cannot be checked: never answered.
                raise
            except Exception as exc:
                # Only the ranking is given up: the keyword answer above is
                # whole and checked, and the catalog that asked still
                # applies its own conditions and authorization to it. The
                # type only: a message may carry paths or text.
                logger.warning(
                    "site search answered by keywords (%s)", type(exc).__name__
                )
                ranked, fallback = None, reasons.LANCE_ERROR
            count_site_search(fallback)
            if ranked is not None:
                first = tuple(hit.uid for hit in ranked.hits)
        answer = (self._answer(catalog, result, first), (self.id,))
        if collector is not None:
            collector.write(keyword=result, ranked=ranked, fallback_reason=fallback)
        if gate.notice is not None:
            declare(gate.notice)
        return answer

    def _answer(
        self, catalog: Any, result: FullTextResult, first: tuple[str, ...] = ()
    ) -> IIBucket:
        """Record ids with a positive score: the best rank scores highest.

        ``first`` (a hybrid ranking) comes before the keyword matches it
        does not hold, which follow in their own order: no match is left
        out. Uids the catalog does not know are dropped."""
        uid_index = _zcatalog(catalog).Indexes[UID_INDEX]._index
        seen = set(first)
        ordered = [
            *first,
            *(
                uid
                for uid in sorted(result.ranks, key=result.ranks.__getitem__)
                if uid not in seen
            ),
        ]
        total = len(ordered)
        pairs = []
        for position, uid in enumerate(ordered):
            rid = uid_index.get(uid)
            if rid is not None:
                pairs.append((rid, total - position))
        # Inserted in record id order: one at a time in rank order is
        # quadratic for a bucket.
        pairs.sort()
        bucket = IIBucket()
        bucket.update(pairs)
        return bucket

    def _empty(self) -> tuple[IIBucket, tuple[str, ...]]:
        return IIBucket(), (self.id,)

    def _refuse(self, reason: str) -> tuple[IIBucket, tuple[str, ...]]:
        declare(reason)
        collector = collector_for(portal_of(aq_parent(aq_inner(self))))
        if collector is not None:
            collector.write(refused_reason=reason)
        return self._empty()


InitializeClass(LanceTextIndex)


def _may_rank_hybrid(request: Mapping[str, Any], acl: Any, site: Any) -> bool:
    """Whether a search asked for the hybrid ranking may have it.

    Only with the site's setting, only for a user's search (tokens: an
    unrestricted search keeps its contract), never for a query that names
    uids (the authorization would be asked for others) or is sorted (the
    catalog would not use the ranking)."""
    from collective.lancedb.vector.vectorize import site_search_mode

    return (
        isinstance(acl, Tokens)
        and UID_INDEX not in request
        and not request.get("sort_on")
        and site_search_mode(site) == HYBRID
    )


def _zcatalog(catalog: Any) -> Any:
    """The ZCatalog that holds the index (the index's parent may be its
    inner catalog)."""
    for item in aq_chain(catalog):
        if IZCatalog.providedBy(item):
            return item
    return catalog


manage_addLanceTextIndexForm = DTMLFile("dtml/addLanceTextIndex", globals())


def manage_addLanceTextIndex(
    self: Any,
    id: str,
    extra: Any = None,
    REQUEST: Any = None,
    RESPONSE: Any = None,
    URL3: Any = None,
) -> Any:
    """Add a LanceTextIndex."""
    return self.manage_addIndex(id, META_TYPE, extra, REQUEST, RESPONSE, URL3)
