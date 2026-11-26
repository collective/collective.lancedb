"""The site's search page (@@search), ranked by hybrid search when the
site's setting says so.

Plone's view and template are kept; only the catalog query it makes is
looked at, after Plone has prepared it (the text munged, the sort order
taken from the site's default). The query asks the full-text index for
the hybrid ranking with an option of its ``SearchableText`` value; the
index decides whether it can give it. Live search (@@ajax-search) is
Plone's own view and is not changed.

After the page is rendered, two lines may be changed, and only when the
page holds Plone's own markup for them: the count line says that results
close in meaning are included when the page asked for the hybrid
ranking, and, with ``site_search_require_text`` on, the page asks for
words instead of searching when neither words nor a filter were given.
"""

from __future__ import annotations

import html as html_text
import logging
import os
import re
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from Acquisition import aq_base
from DateTime import DateTime
from Products.CMFCore.utils import getToolByName
from Products.CMFPlone.browser import search as plone_search
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from ZODB.POSException import ConflictError
from zope.i18n import translate
from zope.i18nmessageid import Message
from zope.i18nmessageid import MessageFactory

from collective.lancedb.catalog.index import HYBRID
from collective.lancedb.catalog.interfaces import ILanceTextIndex
from collective.lancedb.catalog.site import portal_of
from collective.lancedb.snippet.markup import HIDDEN_NUMBER
from collective.lancedb.snippet.markup import count_line_html
from collective.lancedb.vector.vectorize import site_search_mode

logger = logging.getLogger(__name__)

_ = MessageFactory("collective.lancedb")

TEXT_INDEX = "SearchableText"
MODE_OPTION = "lancedb_mode"
REQUIRE_TEXT = "collective.lancedb.site_search_require_text"

HYBRID_COUNT = _(
    "search_results_count_hybrid",
    default=(
        "${number} items matching your search terms or close to them in "
        "meaning (some may not contain the words)."
    ),
)
ENTER_WORDS = _("search_enter_words", default="Enter the words to search for.")
#: Plone's sentence under an empty result list, to recognise it.
NO_RESULTS = Message(
    "description_no_results_found", domain="plone", default="No results were found."
)

#: The date Plone's search page reads as "ever" (and drops below).
EVER = DateTime("1970-01-03")

_TEMPLATE = os.path.join(
    os.path.dirname(plone_search.__file__), "templates", "search.pt"
)


def hybrid_query(context: Any, query: dict[str, Any]) -> dict[str, Any]:
    """``query`` with the full-text search asked for the hybrid ranking,
    when that ranking applies; otherwise ``query`` as it is.

    It applies with the site's setting, a text to search for, results
    sorted by relevance (no ``sort_on``), no uids named, and the add-on's
    index in place.
    """
    text = query.get(TEXT_INDEX)
    if not isinstance(text, str) or not text.strip():
        return query
    if query.get("sort_on") or "UID" in query:
        return query
    catalog = getToolByName(context, "portal_catalog")
    site = portal_of(catalog)
    if site is None or site_search_mode(site) != HYBRID:
        return query
    index = catalog._catalog.indexes.get(TEXT_INDEX)
    if index is None or not ILanceTextIndex.providedBy(aq_base(index)):
        return query
    marked = dict(query)
    marked[TEXT_INDEX] = {"query": text, MODE_OPTION: HYBRID}
    return marked


# -- whether the visitor narrowed the search ---------------------------------------


def has_visitor_filter(
    form: Mapping[str, Any],
    index_names: Iterable[str],
    all_types: Iterable[str],
    defaults: Mapping[str, str | Iterable[str]] | None = None,
) -> bool:
    """Whether the request's form narrows the search by a choice of the
    visitor: a catalog index other than ``SearchableText``, with a value
    that is not empty and not the search form's own default.

    The form's defaults are not counted: every content type (``all_types``,
    the page's ``types_list()``) and a ``created`` date that is not after
    the page's "ever". Values Plone drops when it prepares the query are
    not counted either (a ``created`` that is not a mapping, or whose query
    cannot be compared with a date). ``defaults`` names the values the
    caller's own form sends without a choice of the visitor (a hidden
    path): a value equal to its default is not counted; a single string
    reads as a list of one, empty items are left out, and the other
    strings are compared as they are (not trimmed). The form is
    not validated or repaired: what is counted goes to Plone as it is.
    """
    indexes = set(index_names) - {TEXT_INDEX}
    types = set(all_types)
    for name, value in form.items():
        if name not in indexes or not _given(value):
            continue
        if defaults and name in defaults and _same(value, defaults[name]):
            continue
        if name == "portal_type" and _all_types(value, types):
            continue
        if name == "created" and not _created_narrows(value):
            continue
        return True
    return False


def _given(value: Any) -> bool:
    """Not empty: Plone copies only true values of the form."""
    if not value:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(_given(item) for item in value)
    if _is_mapping(value):
        return _given(value.get("query"))
    return True


def _is_mapping(value: Any) -> bool:
    # ZPublisher's records are not dicts, but read like them.
    return not isinstance(value, str) and callable(getattr(value, "get", None))


def _strings(value: Any) -> frozenset[str] | None:
    """A string or a list of strings as the set of its items that are not
    empty (strings are not trimmed); None for other values."""
    if isinstance(value, str):
        value = [value]
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return frozenset(v for v in value if v.strip())
    return None


def _same(value: Any, default: str | Iterable[str]) -> bool:
    found = _strings(value)
    wanted = _strings(default if isinstance(default, str) else list(default))
    return found is not None and found == wanted


def _all_types(value: Any, types: set[str]) -> bool:
    if _is_mapping(value):
        keys = set(value.keys()) if callable(getattr(value, "keys", None)) else set()
        if keys - {"query"}:
            # An operator or another option: not the page's plain choice.
            return False
        value = value.get("query")
    chosen = _strings(value)
    return chosen is not None and chosen >= types


def _created_narrows(value: Any) -> bool:
    if not _is_mapping(value):
        return False  # Plone drops it (AttributeError).
    query = value.get("query", EVER)
    try:
        return not query <= EVER
    except TypeError:
        return False  # Plone cannot compare it with a date.


def site_search_require_text(site: Any) -> bool:
    """Whether the search page asks for words instead of searching when
    neither words nor a filter were given (False without the record)."""
    registry = getattr(site, "portal_registry", None)
    records = getattr(registry, "records", {})
    return bool(records[REQUIRE_TEXT].value) if REQUIRE_TEXT in records else False


#: The function Plone's search page tidies the words with (its own in
#: Plone 6.0, the one of plone.base from 6.1).
_munge_search_term = (
    getattr(plone_search, "_munge_search_term", None) or plone_search.munge_search_term
)


def _text_is_empty(query: Mapping[str, Any], form: Mapping[str, Any]) -> bool:
    # Read as Plone reads it: the query's value, else the form's, empty
    # when nothing is left once Plone has tidied it.
    text = query.get(TEXT_INDEX)
    if text is None:
        text = form.get(TEXT_INDEX)
    if text is None:
        return True
    return isinstance(text, str) and not _munge_search_term(text).strip()


# -- the page ------------------------------------------------------------------


class SiteSearch(plone_search.Search):
    index = ViewPageTemplateFile(_TEMPLATE)

    _rendering = False
    _hybrid_marked = False
    _text_suppressed = False

    def __call__(self) -> Any:
        self._hybrid_marked = False
        self._text_suppressed = False
        self._rendering = True
        try:
            page = self.index()
        finally:
            # A later results() of the same view is not affected.
            self._rendering = False
        return self._decorate(page)

    def filter_query(self, query: Any) -> Any:
        if self._rendering and self._asks_for_words(query):
            self._text_suppressed = True
            return None
        found = super().filter_query(query)
        # None: nothing to search for, and Plone answers with no results.
        if found is None:
            return None
        marked = hybrid_query(self.context, found)
        if marked is not found:
            self._hybrid_marked = True
        return marked

    def _asks_for_words(self, query: Mapping[str, Any]) -> bool:
        form = self.request.form
        if not site_search_require_text(self._site()):
            return False
        if not _text_is_empty(query, form):
            return False
        catalog = getToolByName(self.context, "portal_catalog")
        return not has_visitor_filter(form, catalog.indexes(), self.types_list())

    def _site(self) -> Any:
        return portal_of(getToolByName(self.context, "portal_catalog"))

    # -- after rendering ------------------------------------------------------------

    def _decorate(self, page: Any) -> Any:
        if not isinstance(page, str):
            return page
        try:
            return self._decorated(page)
        except ConflictError:
            raise
        except Exception as exc:
            # The page as Plone rendered it, never a part of the changes.
            logger.warning(
                "the search page was left as rendered (%s)", type(exc).__name__
            )
            return page

    def _decorated(self, page: str) -> str:
        if self._text_suppressed:
            line = _CountLine.find(page)
            if line is None:
                return page
            text = translate(ENTER_WORDS, context=self.request)
            changed = line.replaced(page, text, HIDDEN_NUMBER)
            if changed is None:
                return page
            expected = translate(NO_RESULTS, context=self.request)
            return _without_no_results(changed, expected)
        if self._hybrid_marked and self._may_rank_hybrid():
            line = _CountLine.find(page)
            if line is None or not line.number.strip().isdigit():
                return page
            if int(line.number.strip()) < 1:
                return page
            text = translate(HYBRID_COUNT, context=self.request)
            changed = line.replaced(page, text, line.number_span)
            return page if changed is None else changed
        return page

    def _may_rank_hybrid(self) -> bool:
        from collective.lancedb.vector import service

        site = self._site()
        return site is not None and service.search_unavailable_reason(site) is None


# -- finding Plone's markup -------------------------------------------------------


@dataclass(frozen=True)
class _Tag:
    name: str
    attrs: tuple[tuple[str, str | None], ...]
    start: int
    end: int
    plain: bool


class _Tags(HTMLParser):
    """The start tags of a page with their offsets. The parser is the one
    reader of tags; the patterns below only read the text between them."""

    def __init__(self, page: str) -> None:
        super().__init__(convert_charrefs=False)
        # HTMLParser counts lines by "\n" only.
        self._lines = [0] + [i + 1 for i, c in enumerate(page) if c == "\n"]
        self.tags: list[_Tag] = []
        self.feed(page)
        self.close()

    def _add(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        line, column = self.getpos()
        start = self._lines[line - 1] + column
        text = self.get_starttag_text() or ""
        names = [name for name, _value in attrs]
        # Plone's markup only: not self-closing, no attribute given twice,
        # no ">" inside an attribute's value.
        plain = not closed and len(set(names)) == len(names) and ">" not in text[:-1]
        self.tags.append(_Tag(tag, tuple(attrs), start, start + len(text), plain))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(tag, attrs, closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(tag, attrs, closed=True)


def _only(tags: list[_Tag], value: str, name: str) -> _Tag | None:
    """The one tag of the page with this id, when it is a plain ``name``."""
    found = [tag for tag in tags if any(n == "id" and v == value for n, v in tag.attrs)]
    if len(found) != 1 or found[0].name != name or not found[0].plain:
        return None
    return found[0]


# These patterns read text and closing tags after a tag the parser found;
# they build none (closing tags are written "<\/" so that they do not read
# as markup made here).
_TEXT = re.compile(r"[^<]*")
_NUMBER_REST = re.compile(r"([^<]*)(<\/span>)[^<]*(?=<\/span>)")
_NOTICE_REST = re.compile(r"([^<]*)<\/div>\s*(?=<\/div>)")


@dataclass(frozen=True)
class _CountLine:
    """Plone's count line: where its inside is, the number span in it."""

    inner_start: int
    inner_end: int
    number_span: str
    number: str

    @classmethod
    def find(cls, page: str) -> _CountLine | None:
        tags = _Tags(page).tags
        line = _only(tags, "results-count", "span")
        number = _only(tags, "search-results-number", "span")
        if line is None or number is None:
            return None
        if _TEXT.fullmatch(page, line.end, number.start) is None:
            return None
        rest = _NUMBER_REST.match(page, number.end)
        if rest is None:
            return None
        return cls(
            inner_start=line.end,
            inner_end=rest.end(),
            number_span=page[number.start : rest.end(2)],
            number=rest.group(1),
        )

    def replaced(self, page: str, text: str, number_span: str) -> str | None:
        """The page with the line saying ``text``; None when the text
        cannot be placed (the number named more than once)."""
        inner = count_line_html(text, number_span)
        if inner is None:
            return None
        return page[: self.inner_start] + inner + page[self.inner_end :]


def _without_no_results(page: str, expected: str) -> str:
    """The page without Plone's "no results" sentence, when the results
    box holds exactly that sentence; otherwise the page as it is."""
    tags = _Tags(page).tags
    box = _only(tags, "search-results", "div")
    if box is None:
        return page
    after = [tag for tag in tags if tag.start >= box.end]
    if not after:
        return page
    notice = after[0]
    if notice.name != "div" or not notice.plain:
        return page
    if page[box.end : notice.start].strip():
        return page
    if notice.attrs != (("class", "alert alert-info"),):
        return page
    rest = _NOTICE_REST.match(page, notice.end)
    if rest is None:
        return page
    found = " ".join(html_text.unescape(rest.group(1)).split())
    if found != " ".join(str(expected).split()):
        return page
    return page[: box.end] + page[rest.end() :]
