"""The final authorization of candidates that come from LanceDB.

A path that starts from LanceDB's candidates (vector and hybrid search)
asks the restricted catalog again for those uids and keeps only the ones it
returns. The keyword search does not need it: it runs the restricted catalog
search itself.

``validate_filters`` is the one check of the filters a caller may pass to
the catalog: an allowlist of keys and of value shapes. Control arguments
(ACL, publication dates, sorting, batching) never come from a request.
A date filter is a ``DateCondition``, read once by the caller; it is
handed to the catalog in the catalog's form.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from typing import Protocol

from collective.lancedb.search.dates import DATE_FILTERS
from collective.lancedb.search.dates import DateCondition
from collective.lancedb.search.dates import catalog_filters
from collective.lancedb.security.restricted import restricted_search

ALLOWED_KEYS: frozenset[str] = frozenset(
    {"portal_type", "review_state", "path", "Language", "Subject", *DATE_FILTERS}
)
#: UIDs per catalog query.
AUTH_CHUNK = 200
#: UIDs per call: at most ten catalog queries.
MAX_CANDIDATES = 2_000


#: A key named in a refusal is cut to this length, so that a caller cannot
#: make the message large.
SHOWN_NAME_LENGTH = 50


class InvalidFilter(ValueError):
    """A key that is not allowed, or a value of a shape that is not read.
    The message names the key, never the value: it is shown to callers."""


def shown_name(name: object) -> str:
    """``name`` as a refusal shows it: cut to ``SHOWN_NAME_LENGTH`` with
    ``...``."""
    text = str(name)
    if len(text) <= SHOWN_NAME_LENGTH:
        return text
    return text[:SHOWN_NAME_LENGTH] + "..."


class TooManyCandidates(ValueError):
    """More uids than one authorization takes; the caller cuts and says so."""


@dataclass(frozen=True)
class AuthorizedHit:
    uid: str
    #: The brain the restricted catalog search returned.
    brain: Any


def validate_filters(filters: Mapping[str, Any]) -> dict[str, Any]:
    """A checked copy of ``filters``; the caller's mapping is not changed."""
    checked: dict[str, Any] = {}
    for key, value in filters.items():
        if key not in ALLOWED_KEYS:
            raise InvalidFilter(f"filter {shown_name(key)!r} is not allowed")
        if key in DATE_FILTERS:
            if not isinstance(value, DateCondition) or value.column != key:
                raise InvalidFilter(
                    f"filter {shown_name(key)!r} takes a date condition"
                )
            checked[key] = value
        elif key == "path" and isinstance(value, Mapping):
            checked[key] = _path_query(value)
        else:
            checked[key] = _strings(key, value)
    return checked


def _strings(key: str, value: Any) -> str | list[str]:
    if isinstance(value, str):
        return value
    if (
        isinstance(value, list | tuple)
        and value
        and all(isinstance(item, str) for item in value)
    ):
        return list(value)
    raise InvalidFilter(
        f"filter {shown_name(key)!r} takes a string or a list of strings"
    )


def _path_query(value: Mapping[Any, Any]) -> dict[str, Any]:
    if "query" not in value or set(value) - {"query", "depth"}:
        raise InvalidFilter("a path filter takes 'query' and 'depth' only")
    checked: dict[str, Any] = {"query": _strings("path", value["query"])}
    if "depth" in value:
        depth = value["depth"]
        if not isinstance(depth, int) or isinstance(depth, bool):
            raise InvalidFilter("the path depth must be an integer")
        checked["depth"] = depth
    return checked


class Authorizer(Protocol):
    """What ranks candidates hands them to: the authorized hits of
    ``uids``, in their order."""

    def authorize(
        self, uids: Sequence[str], *, filters: Mapping[str, Any]
    ) -> list[AuthorizedHit]: ...


class FinalAuthorizer:
    """Keeps the candidate uids that the restricted catalog returns."""

    def __init__(self, catalog: Any) -> None:
        # Passed by the caller rather than looked up, so that the catalog of
        # the site being searched is used.
        self._catalog = catalog

    def authorize(
        self, uids: Sequence[str], *, filters: Mapping[str, Any]
    ) -> list[AuthorizedHit]:
        """The authorized hits, in the order of ``uids``."""
        checked = validate_filters(filters)
        if len(uids) > MAX_CANDIDATES:
            raise TooManyCandidates(f"at most {MAX_CANDIDATES} uids per call")
        wanted = list(dict.fromkeys(uids))
        found: dict[str, Any] = {}
        for start in range(0, len(wanted), AUTH_CHUNK):
            chunk = wanted[start : start + AUTH_CHUNK]
            for brain in restricted_search(
                self._catalog, UID=chunk, **catalog_filters(checked)
            ):
                found.setdefault(brain.UID, brain)
        return [AuthorizedHit(uid, found[uid]) for uid in wanted if uid in found]


class QueryAuthorizer:
    """Keeps the candidate uids that the restricted catalog returns for the
    conditions of the query being answered (see ``restricted.requery``).

    For a search that the restricted catalog itself asked of the full-text
    index: the candidates are checked against all its conditions, not only
    the filters ``validate_filters`` lets through.
    """

    def __init__(self, catalog: Any, query: Mapping[str, Any]) -> None:
        self._catalog = catalog
        self._query = query

    def authorize(
        self, uids: Sequence[str], *, filters: Mapping[str, Any]
    ) -> list[AuthorizedHit]:
        """The authorized hits, in the order of ``uids``. ``filters`` must
        be empty: the conditions are the query's."""
        from collective.lancedb.security.restricted import requery

        if filters:
            raise InvalidFilter("the conditions come from the query")
        if len(uids) > MAX_CANDIDATES:
            raise TooManyCandidates(f"at most {MAX_CANDIDATES} uids per call")
        wanted = list(dict.fromkeys(uids))
        found: dict[str, Any] = {}
        for start in range(0, len(wanted), AUTH_CHUNK):
            chunk = wanted[start : start + AUTH_CHUNK]
            for brain in requery(self._catalog, self._query, chunk):
                found.setdefault(brain.UID, brain)
        return [AuthorizedHit(uid, found[uid]) for uid in wanted if uid in found]
