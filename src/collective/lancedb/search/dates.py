"""Ranges of dates, read once and given both to the catalog and, when the
catalog's rounding is known, to LanceDB as a narrowing of the candidates
of vector and hybrid search.

The rule: LanceDB never leaves out a document the catalog would return.
Its range is widened to the catalog's whole minutes and keeps rows
without a date; what is wider is left out by the catalog, which checks
every candidate last. When that cannot be kept (a value that cannot be
read as the catalog reads it, an index of another kind or rounding, a
match instead of a range), no range is given to LanceDB, and the
catalog's condition stays.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

from collective.lancedb.backend.predicate import RANGE_COLUMNS
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.records import require_aware
from collective.lancedb.catalog.dates import minute_precision
from collective.lancedb.catalog.dates import naive_as_local
from collective.lancedb.catalog.dates import utc_like_catalog

#: The date filters a search takes.
DATE_FILTERS = RANGE_COLUMNS

_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class DateCondition:
    """A condition on a date index: one or two UTC instants and the
    catalog's ``range`` (``min``, ``max``, ``min:max``...; None: a match)."""

    column: str
    values: tuple[datetime, ...]
    range: str | None

    def __post_init__(self) -> None:
        if self.column not in DATE_FILTERS:
            raise ValueError(f"no date condition on {self.column!r}")
        if not isinstance(self.values, tuple) or not 1 <= len(self.values) <= 2:
            raise ValueError("a date condition takes one or two values")
        for value in self.values:
            require_aware("value", value)
        if self.range is not None and not _reads_range(self.range):
            raise ValueError(f"not a range: {self.range!r}")

    def catalog_query(self) -> dict[str, Any]:
        """The condition as the catalog takes it."""
        from DateTime import DateTime

        values = [DateTime(value) for value in self.values]
        query: dict[str, Any] = {"query": values[0] if len(values) == 1 else values}
        if self.range is not None:
            query["range"] = self.range
        return query

    def date_range(self) -> DateRange | None:
        """The range widened to the catalog's whole minutes; None for a
        match. Ends as the catalog reads them: ``min`` takes the smallest
        value as the lower end, ``max`` the largest as the upper end."""
        if self.range is None:
            return None
        low = high = None
        if "min" in self.range:
            low = _minute(min(self.values))
        if "max" in self.range:
            high = _minute(max(self.values)) + _MINUTE
        return DateRange(self.column, low, high)


def _reads_range(value: str) -> bool:
    return "min" in value or "max" in value


def _minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def catalog_filters(filters: Mapping[str, Any]) -> dict[str, Any]:
    """``filters`` with each date condition in the catalog's form."""
    return {
        key: value.catalog_query() if isinstance(value, DateCondition) else value
        for key, value in filters.items()
    }


def ranges_for(conditions: list[DateCondition], catalog: Any) -> tuple[DateRange, ...]:
    """The ranges LanceDB may apply for ``conditions``: those whose index
    rounds as LanceDB's range is widened."""
    found = []
    for condition in conditions:
        if not minute_precision(catalog, condition.column):
            continue
        item = condition.date_range()
        if item is not None:
            found.append(item)
    return tuple(found)


def conditions_in(filters: Mapping[str, Any]) -> list[DateCondition]:
    return [value for value in filters.values() if isinstance(value, DateCondition)]


def query_conditions(query: Mapping[str, Any], catalog: Any) -> list[DateCondition]:
    """The date conditions of a catalog query (the search page's), read as
    the catalog reads them; a condition that cannot be read so is left
    out (the catalog still applies it)."""
    found = []
    for column in DATE_FILTERS:
        if column not in query:
            continue
        condition = _query_condition(column, query[column], catalog)
        if condition is not None:
            found.append(condition)
    return found


def _query_condition(column: str, value: Any, catalog: Any) -> DateCondition | None:
    if not (hasattr(value, "keys") and hasattr(value, "get")):
        # A value alone is a match.
        return None
    if set(value.keys()) - {"query", "range"}:
        # Other options (``not``) change what is matched.
        return None
    given = value.get("range")
    if not isinstance(given, str) or not _reads_range(given):
        return None
    raw = value.get("query")
    raws = list(raw) if isinstance(raw, list | tuple) else [raw]
    if not 1 <= len(raws) <= 2:
        return None
    naive = naive_as_local(catalog, column)
    read = [utc_like_catalog(item, naive) for item in raws]
    if any(item is None for item in read):
        return None
    return DateCondition(
        column, tuple(item for item in read if item is not None), given
    )
