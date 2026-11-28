"""The ACL tokens of the index path, and the predicates of the search paths.

On the index path (``portal_catalog(SearchableText=...)``) the prefilter
uses the ``allowedRolesAndUsers`` value that the restricted catalog search
put into the same query. Plone's ``searchResults``, ``__call__`` and
``search()`` always overwrite that key with the tokens of the current user;
``unrestrictedSearchResults`` does not add it. Building the tokens from the
security manager instead could not tell the two apart and would filter the
results of a trusted unrestricted caller by the current user.

A value that cannot be read fails closed: the index answers nothing and
says why, it never drops the prefilter.

The three functions at the end are the only places of the search paths
that build a ``Predicate``.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from typing import Final

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Acl
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens

KEY = "allowedRolesAndUsers"
_OPERATORS = frozenset({"or", "and"})


class AclUnreadable(ValueError):
    """The query's ACL value has a form the index does not read."""


class _NoTokens:
    """No token at all: the search matches nothing."""

    def __repr__(self) -> str:
        return "NO_TOKENS"


NO_TOKENS: Final = _NoTokens()


def read_tokens(query: Mapping[str, Any]) -> Acl | _NoTokens:
    """The tokens of ``query``'s ``allowedRolesAndUsers``.

    No key: ``UNRESTRICTED`` (an unrestricted search keeps its contract).
    An empty list: ``NO_TOKENS``, and the caller answers nothing without
    asking the backend. With the "and" operator every token is returned:
    LanceDB takes the rows with any of them, a superset, and the catalog's
    own index applies "and".
    """
    if any(name.startswith(KEY + "_") for name in query):
        raise AclUnreadable("a suffixed ACL key is not read")
    if KEY not in query:
        return UNRESTRICTED
    value = query[KEY]
    if isinstance(value, Mapping):
        value = _query_value(value)
    return _tokens(value)


def _query_value(record: Mapping[Any, Any]) -> Any:
    if set(record) - {"query", "operator"} or "query" not in record:
        raise AclUnreadable("only 'query' and 'operator' are read")
    operator = record.get("operator", "or")
    if not isinstance(operator, str) or operator not in _OPERATORS:
        raise AclUnreadable("the operator must be 'or' or 'and'")
    return record["query"]


def _tokens(value: Any) -> Tokens | _NoTokens:
    if isinstance(value, str):
        values: tuple[Any, ...] = (value,)
    elif isinstance(value, list | tuple):
        values = tuple(value)
    else:
        raise AclUnreadable("tokens must be a string or a list of strings")
    if not values:
        return NO_TOKENS
    if not all(isinstance(token, str) and token for token in values):
        raise AclUnreadable("every token must be a non-empty string")
    return Tokens(values)


def index_predicate(site_id: str, acl: Acl) -> Predicate:
    """The predicate of the index path. Publication dates are applied by the
    catalog, so the backend does not filter on them."""
    if not isinstance(acl, Acl):
        raise TypeError("acl must be Tokens or UNRESTRICTED")
    return Predicate(site_id, acl, ANY_TIME)


def display_predicate(site_id: str, tokens: Tokens, uids: Sequence[str]) -> Predicate:
    """The predicate for reading the text shown with results.

    The uids came from a restricted catalog search, which already checked
    the publication dates. Without uids there is nothing to read: the
    caller must not ask.
    """
    if not isinstance(tokens, Tokens):
        raise TypeError("the text is read with the user's tokens only")
    if not uids:
        raise ValueError("no uids: nothing to read")
    return Predicate(site_id, tokens, ANY_TIME, uids=tuple(uids))


def candidate_predicate(
    site_id: str, tokens: Tokens, *, ranges: tuple[DateRange, ...] = ()
) -> Predicate:
    """The predicate of the paths that start from LanceDB's candidates
    (vector and hybrid search).

    The ACL is applied in LanceDB, with the user's tokens only. The
    publication dates are not: every candidate goes through the final
    authorization, which checks them. Without tokens there is nothing to
    ask LanceDB for: the caller answers nothing without calling it.

    ``ranges`` narrow the chunks by the dates a search asks for (see
    ``search.dates``); the final authorization applies them again.
    """
    if not isinstance(tokens, Tokens):
        raise TypeError("candidates are read with the user's tokens only")
    return Predicate(site_id, tokens, ANY_TIME, ranges=ranges)
