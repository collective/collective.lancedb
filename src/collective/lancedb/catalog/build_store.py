"""Where a site keeps its build marker: one ASCII record of its registry.

The registry is reached through the site (``site.portal_registry``), never
through the component registry: a lookup there answers for whatever site the
hook was last set to. The record is created by the install handler in
Python, not in ``registry.xml``, so that applying the profile again does not
reset it.
"""

from __future__ import annotations

import json
from typing import Any

from collective.lancedb.catalog.build_state import Broken
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.build_state import from_values
from collective.lancedb.catalog.build_state import to_values

RECORD = "collective.lancedb.build_state"


def _registry(site: Any) -> Any:
    return site.portal_registry


def load(site: Any) -> Marker | Broken | None:
    """The marker, ``BROKEN`` if it cannot be read, ``None`` if absent."""
    registry = _registry(site)
    if RECORD not in registry.records:
        return None
    value = registry.records[RECORD].value
    if value is None:
        return None
    try:
        return from_values(json.loads(value))
    except ValueError:
        return from_values(None)


def save(site: Any, marker: Marker) -> None:
    """Store ``marker``; nothing is written when the value is the same."""
    from plone.registry import Record
    from plone.registry import field

    value = json.dumps(to_values(marker), sort_keys=True)
    registry = _registry(site)
    if RECORD not in registry.records:
        registry.records[RECORD] = Record(
            field.ASCII(title="collective.lancedb build marker", required=False),
            value,
        )
        return
    record = registry.records[RECORD]
    if record.value != value:
        record.value = value


def remove(site: Any) -> None:
    registry = _registry(site)
    if RECORD in registry.records:
        del registry.records[RECORD]


def catalog_empty(site: Any) -> bool:
    """Whether the catalog holds no object at all. The count includes what
    the current user may not see; it is never shown."""
    return len(site.portal_catalog) == 0
