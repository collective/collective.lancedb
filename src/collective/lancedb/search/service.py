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
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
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
from collective.lancedb.search.dates import catalog_filters
from collective.lancedb.security.acl import display_predicate
from collective.lancedb.security.authorizer import AuthorizedHit
from collective.lancedb.security.authorizer import InvalidFilter
from collective.lancedb.security.authorizer import validate_filters
from collective.lancedb.security.current import VersionsUnreadable
from collective.lancedb.security.current import current_versions
from collective.lancedb.security.tokens import TokenSourceMissing
from collective.lancedb.security.tokens import principal_tokens
from collective.lancedb.security.view import may_view
from collective.lancedb.snippet.window import DEFAULT_LENGTH
from collective.lancedb.snippet.window import Snippet
from collective.lancedb.snippet.window import build_snippet
from collective.lancedb.snippet.window import highlight_terms
from collective.lancedb.text.syntax import ParsedText
from collective.lancedb.text.syntax import parse_catalog_text

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 100
MAX_OFFSET = 1_000
MAX_TEXT_LENGTH = 1_000
#: The leading characters of the body searched for a snippet.
SNIPPET_BODY_LIMIT = 200_000
MODES = ("keyword", "vector", "hybrid")
#: Modes ranked by vector search.
VECTOR_MODES = ("vector", "hybrid")
#: The mode whose search text is a sentence to embed as it is: no syntax.
PLAIN_TEXT_MODE = "vector"

DISPLAY_UNAVAILABLE = "display_unavailable"
#: The user may list the document (Access contents information) but not
#: view it: no snippet of its text.
NOT_VIEWABLE = "not_viewable"
NOT_REQUESTED = "not_requested"
INDEX_NOT_REPLACED = "index_not_replaced"


class SearchUnavailable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidRequest(ValueError):
    """An argument the service does not take."""


class UnknownArguments(InvalidRequest):
    """Arguments the service does not know, by name."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = tuple(sorted(names))
        super().__init__("unknown arguments")


@dataclass(frozen=True)
class SearchRequest:
    text: str
    filters: Mapping[str, Any] = field(default_factory=dict)
    offset: int = 0
    limit: int = 25
    mode: str = "keyword"
    include_snippet: bool = True
    #: The names the caller gave ``offset`` and ``limit`` under, so that a
    #: refusal names what the caller sent.
    page_names: tuple[str, str] = ("offset", "limit")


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
    if request.mode not in MODES:
        raise InvalidRequest("unknown mode")
    offset_name, limit_name = request.page_names
    _check_int(offset_name, request.offset, 0, MAX_OFFSET)
    _check_int(limit_name, request.limit, 1, MAX_PAGE_SIZE)


class SearchService:
    def __init__(self, site: Any) -> None:
        self.site = site
        self.catalog = site.portal_catalog

    def search(self, request: SearchRequest) -> SearchResponse:
        check_request(request)
        index = self.catalog._catalog.indexes.get("SearchableText")
        if index is None or not ILanceTextIndex.providedBy(aq_base(index)):
            # Another index would answer: not this service's answer.
            declare(INDEX_NOT_REPLACED)
            raise SearchUnavailable(INDEX_NOT_REPLACED)
        if request.mode == PLAIN_TEXT_MODE:
            # A sentence to embed as it was typed, not a query: the syntax
            # of the full-text search is not applied to it.
            if not any(character.isalnum() for character in request.text):
                raise InvalidRequest("the search text has no word")
            parsed = None
        else:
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
        if request.mode in VECTOR_MODES:
            return self._ranked(replace(request, filters=filters), parsed)
        assert parsed is not None and parsed.node is not None
        with collected() as seen:
            brains = self.catalog.searchResults(
                SearchableText=request.text, **catalog_filters(filters)
            )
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

    def _ranked(
        self, request: SearchRequest, parsed: ParsedText | None
    ) -> SearchResponse:
        """mode=vector or mode=hybrid: the ranking is vector search's; the
        page, the display reads and the snippets are this service's.

        ``parsed`` is None for mode=vector, whose text is not parsed."""
        from collective.lancedb.vector import service as vector_service

        try:
            vector_service.fetch_depth(
                request.offset, request.limit, names=request.page_names
            )
        except vector_service.DepthExceeded as exc:
            raise InvalidRequest(str(exc)) from exc
        gate = search_gate(self.site)
        if gate.reason is not None:
            declare(gate.reason)
            raise SearchUnavailable(gate.reason)
        if gate.empty or gate.handle is None:
            # A site created without content: nothing to rank.
            return SearchResponse((), False, None, False, request.mode)
        if gate.notice is not None:
            declare(gate.notice)
        try:
            tokens = principal_tokens(self.catalog)
        except TokenSourceMissing as exc:
            # Never searched without the user's tokens.
            declare(reasons.ACL_UNREADABLE)
            raise SearchUnavailable(reasons.ACL_UNREADABLE) from exc
        from collective.lancedb.search.rerank import reranker_for

        ranked = vector_service.ranked_hits(
            gate.handle,
            self.catalog,
            request,
            parsed,
            tokens,
            # The text as it was asked.
            rerank=reranker_for(self.site, request.text),
        )
        end = request.offset + request.limit
        hits = list(ranked.hits[request.offset : end])
        if request.include_snippet and hits:
            # Words are marked where the keyword side found the document.
            # A vector search has no such side: its excerpts are those of
            # the nearest chunks.
            terms = () if parsed is None else highlight_terms(parsed.node)  # type: ignore[arg-type]
            items = self._with_snippets(hits, terms, spans=ranked.spans)
        else:
            items = tuple(SearchItem(hit, None, NOT_REQUESTED) for hit in hits)
        return SearchResponse(
            items=items,
            has_more=len(ranked.hits) > end,
            total=None,
            truncated=ranked.truncated,
            mode=request.mode,
        )

    def _with_snippets(
        self,
        hits: Sequence[AuthorizedHit],
        terms: Sequence[str],
        *,
        spans: Mapping[str, tuple[int, int]] | None = None,
    ) -> tuple[SearchItem, ...]:
        from collective.lancedb.vector.snippet import span_snippet

        # Checked before any text is read: the text of a document the user
        # may not view is never read, whatever the mode.
        viewable = {hit.uid: may_view(hit.brain) for hit in hits}
        texts = self._read_display([hit for hit in hits if viewable[hit.uid]])
        items = []
        for hit in hits:
            seen = viewable[hit.uid]
            if seen is False:
                items.append(SearchItem(hit, None, NOT_VIEWABLE))
                continue
            text = None if seen is None else texts.get(hit.uid)
            if text is None:
                items.append(SearchItem(hit, None, DISPLAY_UNAVAILABLE))
                continue
            span = None if spans is None else spans.get(hit.uid)
            if span is not None:
                # Found by meaning only: the excerpt of its nearest chunk.
                found = span_snippet(text, *span, max_chars=DEFAULT_LENGTH)
                if found is None:
                    items.append(SearchItem(hit, None, DISPLAY_UNAVAILABLE))
                else:
                    items.append(SearchItem(hit, found, None))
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
        if not uids:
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
                display_predicate(handle.site_id, tokens, uids),
                current=current_versions(self.site),
                body_limit=SNIPPET_BODY_LIMIT,
            )
        except ConflictError:
            raise
        except VersionsUnreadable:
            # Nothing is shown when the versions cannot be read.
            logger.warning("the body versions could not be read; no snippet is shown")
            return {}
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
