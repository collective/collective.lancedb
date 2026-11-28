"""A restricted catalog search that checks publication dates on the results.

ZCatalog is asked for the ACL only (``show_inactive=True``), and the dates
are applied with the date index to the record ids it returned. Letting the
catalog apply the date index itself can put that index first in its query
plan, where it unions the whole index: slow on a large site.

Who may see inactive content is Plone's own ``allow_inactive``; the date
rules (rounding, both ends) are the date index's own. Nothing here compares
dates.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any

from BTrees.IIBTree import IISet
from DateTime import DateTime
from ZODB.POSException import ConflictError

logger = logging.getLogger(__name__)

SHOW_INACTIVE = "show_inactive"
DATE_INDEX = "effectiveRange"
_MISSING = object()


def restricted_search(catalog: Any, **kw: Any) -> list[Any]:
    """``catalog.searchResults(**kw)``, with the dates checked on the results.

    Only this function may pass ``show_inactive``: a caller passing it gets
    ``ValueError``.
    """
    if SHOW_INACTIVE in kw:
        raise ValueError("show_inactive is set by restricted_search only")
    skip = _may_see_inactive(catalog, kw)
    if not skip:
        # Plone would overwrite it with the current time; the dates are
        # checked below instead.
        kw.pop(DATE_INDEX, None)
    brains = list(catalog.searchResults(show_inactive=True, **kw))
    if skip:
        return brains
    return _active(catalog, brains)


def _may_see_inactive(catalog: Any, kw: dict[str, Any]) -> bool:
    try:
        return bool(catalog.allow_inactive(dict(kw)))
    except ConflictError:
        raise
    except Exception:
        # Check the dates rather than show what may be hidden.
        logger.warning("allow_inactive failed; checking publication dates")
        return False


def _active(catalog: Any, brains: list[Any]) -> list[Any]:
    try:
        index = catalog.Indexes[DATE_INDEX]
    except KeyError:
        # Plone skips a missing date index silently; without it nothing can
        # be shown as published.
        logger.error("the catalog has no %s index; nothing is returned", DATE_INDEX)
        return []
    known: list[int] = []
    missing = 0
    for brain in brains:
        rid = brain.getRID()
        if index.getEntryForObject(rid, _MISSING) is _MISSING:
            missing += 1
        else:
            known.append(rid)
    if missing:
        logger.warning("%d candidates without a date entry were dropped", missing)
    if not known:
        return []
    applied = index._apply_index({DATE_INDEX: DateTime()}, IISet(known))
    active = set(applied[0]) if applied is not None else set()
    return [brain for brain in brains if brain.getRID() in active]


#: What a catalog query holds besides its conditions: the full-text query
#: being answered, and how the answer is sorted and cut.
REQUERY_DROPPED = (
    "SearchableText",
    "sort_on",
    "sort_order",
    "sort_limit",
    "b_start",
    "b_size",
)


def requery(catalog: Any, query: Mapping[str, Any], uids: Sequence[str]) -> list[Any]:
    """The brains of ``uids`` that the restricted catalog returns for the
    conditions of ``query``, a query the restricted catalog has already
    prepared (it holds the user's ACL and, unless the user may see inactive
    content, the publication dates of its own time).

    The full-text query is left out, so the full-text index is not asked
    again. ``show_inactive`` keeps Plone from setting the dates anew: the
    dates of ``query`` stay, and the catalog sets the ACL of the current
    user again. ``query`` itself is not changed. Errors are raised.
    """
    conditions = {
        key: value for key, value in query.items() if key not in REQUERY_DROPPED
    }
    conditions["UID"] = list(uids)
    conditions[SHOW_INACTIVE] = True
    # Keyword arguments only: Plone writes the ACL into them, and a value
    # given in a positional query would be merged with those by ZCatalog.
    return list(catalog.searchResults(**conditions))
