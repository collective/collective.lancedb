"""The status of Plone's own REST searches when full-text search fails.

``@search`` and ``@querystring-search`` keep their contract, except that a
full-text search that is not available answers 503 instead of a normal
looking empty result. An expression that cannot be read, and a caller's
mistake, keep the 200 with no items (the header says why): clients send
what users type, and a 400 would break them. The service's own reasons
decide, not the whole request's: an auxiliary search that failed earlier in
the request does not turn a good answer into a 503.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from typing import Any

from plone.restapi.services.querystringsearch import get as querystring_get
from plone.restapi.services.search import get as search_get

from collective.lancedb import reasons
from collective.lancedb.declare import collected
from collective.lancedb.security.authorizer import shown_name

MESSAGES = {
    503: ("ServiceUnavailable", "Full-text search is not available."),
    400: ("BadRequest", "The full-text search expression cannot be used."),
    501: ("NotImplemented", "This search mode is not offered by this site."),
}
INVALID_MESSAGE = "The search request has an argument that is not accepted."
#: The refused arguments named in a message: at most this many, each cut
#: by ``shown_name``, so that a request cannot make the answer large.
REFUSED_NAMES = 10


def status_for(found: Sequence[str], *, strict_syntax: bool) -> tuple[int, str] | None:
    """(status, the reason it stands for), or None to keep the 200.

    Availability first (503). Expressions answer 400 only on the new search
    service (``strict_syntax``); a caller's mistake and a notice never
    change the status here.
    """
    for reason in found:
        if reasons.kind(reason) == "availability":
            return 503, reason
    if strict_syntax:
        for reason in found:
            if reasons.kind(reason) == "syntax":
                return 400, reason
    return None


def error_body(
    status: int, reason: str, *, refused: Sequence[str] = (), why: str = ""
) -> dict[str, Any]:
    """The error body: a type, a fixed message and the reason; never uids,
    counts or the query. ``refused`` names the arguments a request may not
    give; their values are never shown. ``why`` is the service's own
    sentence for a refused request (an ``InvalidRequest``): it names
    arguments and limits, never the values given."""
    error_type, message = MESSAGES[status]
    if reason == "invalid_request":
        message = INVALID_MESSAGE
        if why and not refused:
            message = f"{message.removesuffix('.')}: {why}."
        if refused:
            shown = [shown_name(name) for name in refused[:REFUSED_NAMES]]
            names = ", ".join(shown)
            if len(refused) > REFUSED_NAMES:
                names += f" and {len(refused) - REFUSED_NAMES} more"
            hint = "; use q for the text" if "SearchableText" in refused else ""
            message = f"{message} Not accepted: {names}{hint}."
    return {"error": {"type": error_type, "message": message, "reason": reason}}


def reply_with_status(service: Any, reply: Callable[[], Any]) -> Any:
    with collected() as seen:
        result = reply()
    found = status_for(seen, strict_syntax=False)
    if found is None:
        return result
    status, reason = found
    service.request.response.setStatus(status)
    return error_body(status, reason)


class SearchGet(search_get.SearchGet):
    def reply(self) -> Any:
        return reply_with_status(self, super().reply)


class QuerystringSearchGet(querystring_get.QuerystringSearchGet):
    def reply(self) -> Any:
        return reply_with_status(self, super().reply)


class QuerystringSearchPost(querystring_get.QuerystringSearchPost):
    def reply(self) -> Any:
        return reply_with_status(self, super().reply)
