"""``@lancedb-search``: full-text search with snippets over REST.

Arguments the service does not know are refused (400), never ignored:
control arguments (dates, ACL, sorting) cannot come from a request. The
response holds plain text and highlight positions (code points), never
HTML, and no score or count from before authorization.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

from plone.restapi.services import Service

from collective.lancedb import reasons
from collective.lancedb.catalog.dates import CEILING_YEAR
from collective.lancedb.catalog.dates import FLOOR_YEAR
from collective.lancedb.restapi.status import error_body
from collective.lancedb.restapi.status import status_for
from collective.lancedb.search.dates import DATE_FILTERS
from collective.lancedb.search.dates import DateCondition
from collective.lancedb.search.service import InvalidRequest
from collective.lancedb.search.service import SearchItem
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.search.service import SearchService
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.search.service import UnknownArguments

FILTER_NAMES = ("portal_type", "review_state", "Language", "Subject")
#: ``<name>.query`` and ``<name>.range`` of each date filter.
DATE_ARGUMENTS = tuple(
    f"{name}.{part}" for name in DATE_FILTERS for part in ("query", "range")
)
ACCEPTED = frozenset(
    {
        "q",
        "mode",
        "b_start",
        "b_size",
        "snippet",
        "path",
        "path.depth",
        *FILTER_NAMES,
        *DATE_ARGUMENTS,
    }
)
INVALID_REQUEST = "invalid_request"


def _one(form: Any, name: str) -> str | None:
    value = form.get(name)
    if value is None:
        return None
    if isinstance(value, list | tuple):
        raise InvalidRequest(f"{name} takes one value")
    return str(value)


def _instant(text: str, name: str) -> datetime:
    """An ISO 8601 date or date and time; without a time zone, UTC.

    Only years from 1002 to 2498, both as supplied and after conversion to
    UTC, are taken (``catalog.dates``): a limit of this service, not of the
    catalog's date index. The worker writes
    dates outside them as no date, and within them every value can be
    moved to UTC, widened to the next minute and given to the catalog.
    """
    try:
        value = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InvalidRequest(f"{name} must be an ISO 8601 date") from exc
    if not FLOOR_YEAR < value.year < CEILING_YEAR:
        raise InvalidRequest(f"{name} is outside the dates that are indexed")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    found = value.astimezone(UTC)
    if not FLOOR_YEAR < found.year < CEILING_YEAR:
        raise InvalidRequest(f"{name} is outside the dates that are indexed")
    return found


def _date_condition(form: Any, name: str) -> DateCondition | None:
    """``<name>.query`` (one or two dates) with ``<name>.range``."""
    query = form.get(f"{name}.query")
    given = _one(form, f"{name}.range")
    if query is None:
        if given is not None:
            raise InvalidRequest(f"{name}.range needs {name}.query")
        return None
    texts = (
        [str(item) for item in query]
        if isinstance(query, list | tuple)
        else [str(query)]
    )
    if not 1 <= len(texts) <= 2:
        raise InvalidRequest(f"{name}.query takes one or two dates")
    if given is not None and "min" not in given and "max" not in given:
        raise InvalidRequest(f"{name}.range takes min, max or min:max")
    values = tuple(_instant(text, f"{name}.query") for text in texts)
    return DateCondition(name, values, given)


def _int(form: Any, name: str, default: int) -> int:
    value = _one(form, name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise InvalidRequest(f"{name} must be an integer") from exc


class LanceSearchGet(Service):
    def reply(self) -> dict[str, Any]:
        response = self.request.response
        # Results depend on the user.
        response.setHeader("Cache-Control", "no-store")
        try:
            search_request = self._search_request()
            result = SearchService(self._site()).search(search_request)
        except UnknownArguments as exc:
            response.setStatus(400)
            return error_body(400, INVALID_REQUEST, refused=exc.names)
        except InvalidRequest as exc:
            response.setStatus(400)
            return error_body(400, INVALID_REQUEST, why=str(exc))
        except SearchUnavailable as exc:
            if reasons.kind(exc.reason) == "not_offered":
                response.setStatus(501)
                return error_body(501, exc.reason)
            found = status_for([exc.reason], strict_syntax=True)
            status, reason = found if found is not None else (503, exc.reason)
            response.setStatus(status)
            return error_body(status, reason)
        response.setHeader("Cache-Control", "no-store")
        return {
            "@id": self.request["ACTUAL_URL"]
            + (
                f"?{self.request['QUERY_STRING']}"
                if self.request["QUERY_STRING"]
                else ""
            ),
            "mode": result.mode,
            "b_start": search_request.offset,
            "b_size": search_request.limit,
            "has_more": result.has_more,
            "items_total": result.total,
            "truncated": result.truncated,
            "items": [self._item(item) for item in result.items],
        }

    def _site(self) -> Any:
        # Through acquisition, like the index: not the hook's site.
        from collective.lancedb.catalog.site import portal_of

        site = portal_of(self.context)
        if site is None:
            raise SearchUnavailable(reasons.LANCE_UNAVAILABLE)
        return site

    def _search_request(self) -> SearchRequest:
        form = self.request.form
        unknown = set(form) - ACCEPTED
        if unknown:
            raise UnknownArguments(unknown)
        text = _one(form, "q")
        if not text:
            raise InvalidRequest("q is required")
        snippet = (_one(form, "snippet") or "1").lower() not in ("0", "false")
        filters: dict[str, Any] = {}
        for name in FILTER_NAMES:
            if name in form:
                value = form[name]
                filters[name] = (
                    list(value) if isinstance(value, list | tuple) else value
                )
        for name in DATE_FILTERS:
            condition = _date_condition(form, name)
            if condition is not None:
                filters[name] = condition
        filters["path"] = self._path(form)
        return SearchRequest(
            text=text,
            filters=filters,
            offset=_int(form, "b_start", 0),
            limit=_int(form, "b_size", 25),
            mode=_one(form, "mode") or "keyword",
            include_snippet=snippet,
            page_names=("b_start", "b_size"),
        )

    def _path(self, form: Any) -> Any:
        """The path filter: the given path below the navigation root, or the
        context's path; with path.depth when given."""
        from zope.component import getMultiAdapter

        given = _one(form, "path")
        if given is None:
            path = "/".join(self.context.getPhysicalPath())
        else:
            if not given.startswith("/"):
                raise InvalidRequest("path must start with /")
            state = getMultiAdapter(
                (self.context, self.request), name="plone_portal_state"
            )
            root = state.navigation_root_path().rstrip("/")
            path = root + given.rstrip("/") if given != "/" else root
        depth = _one(form, "path.depth")
        if depth is None:
            return path
        try:
            return {"query": path, "depth": int(depth)}
        except ValueError as exc:
            raise InvalidRequest("path.depth must be an integer") from exc

    def _item(self, item: SearchItem) -> dict[str, Any]:
        brain = item.hit.brain
        snippet = item.snippet
        return {
            "@id": brain.getURL(),
            "@type": _metadata(brain.portal_type),
            "UID": brain.UID,
            "title": _metadata(brain.Title),
            "description": _metadata(brain.Description),
            "review_state": _metadata(brain.review_state),
            "snippet": None
            if snippet is None
            else {
                "text": snippet.text,
                "source": snippet.source,
                "highlights": [list(r) for r in snippet.highlights],
                "matched": snippet.matched,
                "omitted_highlights": snippet.omitted_highlights,
                "truncated_highlights": snippet.truncated_highlights,
            },
            "snippet_unavailable": item.snippet_unavailable,
        }


def _metadata(value: Any) -> Any:
    """A catalog metadata value for JSON: the catalog's missing value (the
    site root has no review state, for one) becomes null."""
    from Missing import Value as MISSING

    return None if value is MISSING else value
