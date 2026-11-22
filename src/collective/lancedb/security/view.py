"""Whether the current user may view the document of a catalog brain.

Plone lists a document to whoever has Access contents information on it
(the catalog's ``allowedRolesAndUsers``), and keeps View for its content.
A snippet is taken from the content, so it is made only for documents the
user may view. This is the only module that resolves a brain's object
without the security checks: the object never leaves this module, and the
check runs on it with the request's own security manager.
"""

from __future__ import annotations

from typing import Any

from AccessControl import getSecurityManager
from ZODB.POSException import ConflictError

VIEW = "View"


def may_view(brain: Any) -> bool | None:
    """True or False for the brain's document; None when that cannot be
    told (no object, another object at its path, or a failing check). A
    ConflictError goes up: the transaction is retried."""
    from plone.uuid.interfaces import IUUID

    try:
        obj = brain._unrestrictedGetObject()
        # The path is traversed: a vanished document may leave an acquired
        # namesake there, whose permissions say nothing of the document.
        if obj is None or IUUID(obj, None) != brain.UID:
            return None
        return _check(obj)
    except ConflictError:
        raise
    except Exception:
        return None


def _check(obj: Any) -> bool:
    return bool(getSecurityManager().checkPermission(VIEW, obj))
