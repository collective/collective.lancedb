"""The ACL tokens of the current user, for the service paths.

The tokens come from the catalog's own ``_listAllowedRolesAndUsers``, the
function that also fills its ``allowedRolesAndUsers`` index: the ACL column
written to LanceDB and the tokens a search asks for have one definition.
This is the only module that touches that private name.

Tokens come from the security manager only, never from a request parameter
or a job payload. The index path does not use this module: it reads the
tokens Plone put into the catalog query (``security.acl.read_tokens``).
"""

from __future__ import annotations

from typing import Any

from AccessControl import getSecurityManager

from collective.lancedb.backend.predicate import Tokens


class TokenSourceMissing(RuntimeError):
    """The catalog cannot list the tokens of the current user."""


def principal_tokens(catalog: Any) -> Tokens:
    """The tokens of the current user. Never empty: an empty answer raises,
    so that no caller can fall back to "no filter"."""
    source = getattr(catalog, "_listAllowedRolesAndUsers", None)
    if source is None:
        raise TokenSourceMissing("the catalog does not list the user's tokens")
    values = source(getSecurityManager().getUser())
    if not values:
        raise TokenSourceMissing("the catalog listed no token for the user")
    return Tokens(tuple(values))
