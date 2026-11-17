"""The search service behind ``@lancedb-search``.

A keyword search is the index path itself: one restricted
``searchResults(SearchableText=..., **filters)`` call, so that filtering,
authorization and publication dates are ZCatalog's, and the REST search
finds exactly what ``portal_catalog`` finds. Snippets are read afterwards,
for the page's hits only, through the search gate, with the user's own ACL
tokens, and only for documents whose text is known to be the current one.

This is the only module that reads text from the backend.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from Acquisition import aq_base
from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.records import DocumentText
from collective.lancedb.catalog.gate import search_gate
from collective.lancedb.catalog.interfaces import ILanceTextIndex
from collective.lancedb.declare import collected
from collective.lancedb.declare import declare
from collective.lancedb.security.acl import display_predicate
from collective.lancedb.security.authorizer import AuthorizedHit
from collective.lancedb.security.authorizer import InvalidFilter
from collective.lancedb.security.authorizer import validate_filters
from collective.lancedb.security.tokens import TokenSourceMissing
from collective.lancedb.security.tokens import principal_tokens
from collective.lancedb.snippet.window import Snippet
from collective.lancedb.snippet.window import build_snippet
from collective.lancedb.snippet.window import highlight_terms
from collective.lancedb.text.syntax import parse_catalog_text

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 100
MAX_OFFSET = 1_000
MAX_TEXT_LENGTH = 1_000
#: The leading characters of the body searched for a snippet.
SNIPPET_BODY_LIMIT = 200_000
MODES = ("keyword",)
#: Modes another part of the add-on offers; refused until it is installed.
LATER_MODES = ("vector", "hybrid")

DISPLAY_UNAVAILABLE = "display_unavailable"
NOT_REQUESTED = "not_requested"
INDEX_NOT_REPLACED = "index_not_replaced"


class SearchUnavailable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidRequest(ValueError):
    """An argument the service does not take."""


@dataclass(frozen=True)
class SearchRequest:
    text: str
    filters: Mapping[str, Any] = field(default_factory=dict)
    offset: int = 0
    limit: int = 25
    mode: str = "keyword"
    include_snippet: bool = True


@dataclass(frozen=True)
class SearchItem:
    hit: AuthorizedHit
    snippet: Snippet | None
    #: Why there is no snippet (a fixed value), or None.
    snippet_unavailable: str | None


@dataclass(frozen=True)
class SearchResponse:
    items: tuple[SearchItem, ...]
    has_more: bool
    #: The number of results after authorization and filters (keyword).
    total: int | None
    truncated: bool
    mode: str


def _check_int(name: str, value: Any, low: int, high: int) -> None:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not low <= value <= high
    ):
        raise InvalidRequest(f"{name} must be an integer from {low} to {high}")


def check_request(request: SearchRequest) -> None:
    if not isinstance(request.text, str) or not request.text.strip():
        raise InvalidRequest("the search text is required")
    if len(request.text) > MAX_TEXT_LENGTH:
        raise InvalidRequest(f"the search text is longer than {MAX_TEXT_LENGTH}")
    if request.mode not in MODES and request.mode not in LATER_MODES:
        raise InvalidRequest("unknown mode")
    _check_int("offset", request.offset, 0, MAX_OFFSET)
    _check_int("limit", request.limit, 1, MAX_PAGE_SIZE)


def display_unsafe_uids(site: Any, uids: Sequence[str]) -> frozenset[str]:
    """The uids whose text may not be shown.

    A document whose text write has not succeeded (pending, waiting for a
    retry, dead) may still have an older text in its row: showing it could
    reveal a version the reader never had access to. While a restarted build
    runs, no row is trusted. When this cannot be checked, nothing is shown.
    """
    from collective.lancedb.indexing.outbox import get_outbox

    try:
        outbox = get_outbox(site)
        if outbox is None or outbox.rows_untrusted():
            return frozenset(uids)
        return frozenset(outbox.body_unsettled(uids)) & frozenset(uids)
    except ConflictError:
        raise
    except Exception:
        logger.warning("the text versions could not be checked; no snippet is shown")
        return frozenset(uids)


class SearchService:
    def __init__(self, site: Any) -> None:
        self.site = site
        self.catalog = site.portal_catalog

    def search(self, request: SearchRequest) -> SearchResponse:
        check_request(request)
        if request.mode in LATER_MODES:
            declare(reasons.VECTOR_NOT_INSTALLED)
            raise SearchUnavailable(reasons.VECTOR_NOT_INSTALLED)
        index = self.catalog._catalog.indexes.get("SearchableText")
        if index is None or not ILanceTextIndex.providedBy(aq_base(index)):
            # Another index would answer: not this service's answer.
            declare(INDEX_NOT_REPLACED)
            raise SearchUnavailable(INDEX_NOT_REPLACED)
        parsed = parse_catalog_text(request.text)
        if parsed.empty:
            raise InvalidRequest("the search text has no word")
        if parsed.reason is not None:
            declare(parsed.reason)
            raise SearchUnavailable(parsed.reason)
        assert parsed.node is not None
        try:
            filters = validate_filters(request.filters)
        except InvalidFilter as exc:
            raise InvalidRequest(str(exc)) from exc
        with collected() as seen:
            brains = self.catalog.searchResults(SearchableText=request.text, **filters)
        refused = _first_refusal(seen)
        if refused is not None:
            raise SearchUnavailable(refused)
        total = len(brains)
        end = request.offset + request.limit
        hits = [
            AuthorizedHit(brain.UID, brain) for brain in brains[request.offset : end]
        ]
        if request.include_snippet and hits:
            items = self._with_snippets(hits, highlight_terms(parsed.node))
        else:
            items = tuple(SearchItem(hit, None, NOT_REQUESTED) for hit in hits)
        return SearchResponse(
            items=items,
            has_more=total > end,
            total=total,
            truncated=False,
            mode=request.mode,
        )

    def _with_snippets(
        self, hits: Sequence[AuthorizedHit], terms: Sequence[str]
    ) -> tuple[SearchItem, ...]:
        texts = self._read_display(hits)
        items = []
        for hit in hits:
            text = texts.get(hit.uid)
            if text is None:
                items.append(SearchItem(hit, None, DISPLAY_UNAVAILABLE))
                continue
            fields = {
                "title": text.title,
                # The backend keeps a null description; snippets want text.
                "description": text.description or "",
                "body": text.body,
            }
            items.append(SearchItem(hit, build_snippet(fields, terms), None))
        return tuple(items)

    def _read_display(self, hits: Sequence[AuthorizedHit]) -> dict[str, DocumentText]:
        """The text of the page's hits that may be shown; others are left out.

        Takes authorized hits only: text is read for documents the restricted
        catalog returned, never for a uid from elsewhere.
        """
        uids = [hit.uid for hit in hits]
        unsafe = display_unsafe_uids(self.site, uids)
        readable = [uid for uid in uids if uid not in unsafe]
        if not readable:
            return {}
        gate = search_gate(self.site)
        if gate.reason is not None or gate.empty or gate.handle is None:
            return {}
        try:
            tokens = principal_tokens(self.catalog)
        except TokenSourceMissing:
            return {}
        handle = gate.handle
        try:
            return handle.backend.fetch_texts(
                handle.table,
                display_predicate(handle.site_id, tokens, readable),
                body_limit=SNIPPET_BODY_LIMIT,
            )
        except ConflictError:
            raise
        except BackendError as exc:
            # The search itself is right; only the snippets are missing.
            logger.warning("snippets could not be read (%s)", type(exc).__name__)
            return {}


def _first_refusal(seen: Sequence[str]) -> str | None:
    for reason in seen:
        if reasons.kind(reason) == "availability":
            return reason
    for reason in seen:
        if reasons.kind(reason) == "syntax":
            return reason
    return None
