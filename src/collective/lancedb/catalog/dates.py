"""Dates read as the catalog's ``DateIndex`` reads them.

The rows of the documents and chunks tables carry dates as UTC instants;
a range given to the catalog is compared with the same instants in
LanceDB. Both must be read the way the catalog reads a value, or a row
the catalog finds in a range could be left out before the catalog sees it:

- a ``DateTime`` (and a string, made a ``DateTime`` first) is moved to UTC
  first, so that a ``DateTime`` without a time zone is the server's local
  time, as ``DateTime`` itself takes it;
- a Python ``datetime`` without a time zone is local time or UTC as the
  index's ``index_naive_time_as_local`` says. When that setting cannot be
  read, such a value is no date at all (``None``): a row without a date is
  never left out by a range.
"""

from __future__ import annotations

from datetime import UTC
from datetime import date
from datetime import datetime
from typing import Any

#: Plone marks "no publication date" and "never expires" with dates far in
#: the past and the future (besides Dexterity's own markers); they are
#: read as no date at all.
FLOOR_YEAR = 1001
CEILING_YEAR = 2499


def naive_as_local(catalog: Any, name: str) -> bool | None:
    """The ``index_naive_time_as_local`` of the catalog's ``DateIndex``
    called ``name``; None when there is no such index or it cannot be read."""
    try:
        index = catalog._catalog.indexes[name]
    except (AttributeError, KeyError, TypeError):
        return None
    if getattr(index, "meta_type", None) != "DateIndex":
        return None
    value = getattr(index, "index_naive_time_as_local", None)
    if isinstance(value, bool | int):
        return bool(value)
    return None


def _no_date_markers() -> tuple[Any, ...]:
    try:
        from plone.dexterity.content import CEILING_DATE
        from plone.dexterity.content import FLOOR_DATE
    except ImportError:  # pragma: no cover
        return ()
    return (FLOOR_DATE, CEILING_DATE)


def _local_zone() -> Any:
    from Products.PluginIndexes.DateIndex.DateIndex import Local

    return Local


def _within(year: int) -> bool:
    return FLOOR_YEAR < year < CEILING_YEAR


def utc_like_catalog(value: Any, naive_as_local: bool | None) -> datetime | None:
    """The UTC instant the catalog's ``DateIndex`` reads from ``value``;
    None for no date (a marker, a year out of range, a value the index
    would not read, or a naive ``datetime`` while ``naive_as_local`` is
    not known)."""
    from DateTime import DateTime

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not value:
            return None
        try:
            value = DateTime(value)
        except Exception:
            return None
    if isinstance(value, DateTime):
        # Dexterity's markers are made in the server's time zone when it
        # starts, so they are compared as they are, not by their year.
        if any(value == marker for marker in _no_date_markers()):
            return None
        return _from_parts(value.toZone("UTC").parts())
    if isinstance(value, int | float):
        try:
            found = datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
        return found if _within(found.year) else None
    if isinstance(value, datetime):
        if not _within(value.year):
            return None
        if value.tzinfo is None:
            if naive_as_local is None:
                return None
            # Local time as the index reads it: from the parts of the value
            # (mktime, without the fold), which Python's own astimezone does
            # not do for an hour repeated or skipped by daylight time.
            value = value.replace(tzinfo=_local_zone() if naive_as_local else UTC)
        found = value.astimezone(UTC)
        return found if _within(found.year) else None
    if isinstance(value, date):
        # The catalog reads a date's midnight as UTC.
        if not _within(value.year):
            return None
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return None


def _from_parts(parts: tuple[Any, ...]) -> datetime | None:
    year, month, day, hour, minute, second = (parts + (0,) * 6)[:6]
    if not _within(int(year)):
        return None
    whole = int(second)
    micro = min(round((float(second) - whole) * 1_000_000), 999_999)
    return datetime(
        int(year),
        int(month),
        int(day),
        int(hour),
        int(minute),
        whole,
        micro,
        tzinfo=UTC,
    )


def minute_precision(catalog: Any, name: str) -> bool:
    """Whether the catalog's index ``name`` is a ``DateIndex`` that keeps
    whole minutes. A range is given to LanceDB only for such an index: its
    rounding is known. The index flattens its keys only for a ``precision``
    above 1, so 0 (Plone's setting) and 1 (the index's default) both keep
    whole minutes."""
    try:
        index = catalog._catalog.indexes[name]
    except (AttributeError, KeyError, TypeError):
        return False
    if getattr(index, "meta_type", None) != "DateIndex":
        return False
    precision = getattr(index, "precision", None)
    return (
        isinstance(precision, int)
        and not isinstance(precision, bool)
        and precision in (0, 1)
    )
