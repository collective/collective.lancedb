"""The filter of every search, built in one place.

``Predicate`` has no defaults for the site, the ACL and the publication
dates: a search that does not restrict one of them says so by name
(``UNRESTRICTED``, ``ANY_TIME``), so a forgotten filter cannot be written.
Which modules may use those two names is a quality gate.

``compile_predicate`` is the only place that builds a LanceDB filter string.
``predicate_matches`` evaluates the same predicate in Python (for the fake
backend); the contract tests check that both give the same answer.
"""

from __future__ import annotations

from collections.abc import Collection
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from typing import Final

from collective.lancedb.backend.records import require_aware


@dataclass(frozen=True)
class Tokens:
    """Rows must carry at least one of these ACL tokens."""

    values: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.values, tuple):
            raise TypeError("Tokens.values must be a tuple")
        # A search without tokens would match no row through the ACL; asking
        # for it is a mistake in the caller.
        if not self.values:
            raise ValueError("Tokens needs at least one token")


class _Unrestricted:
    """Do not filter on the ACL."""

    def __repr__(self) -> str:
        return "UNRESTRICTED"


UNRESTRICTED: Final = _Unrestricted()

Acl = Tokens | _Unrestricted


@dataclass(frozen=True)
class ActiveAt:
    """Rows must be published at ``now``."""

    now: datetime

    def __post_init__(self) -> None:
        if self.now is None:
            raise ValueError("ActiveAt.now is required")
        require_aware("now", self.now)


class _AnyTime:
    """Do not filter on the publication dates."""

    def __repr__(self) -> str:
        return "ANY_TIME"


ANY_TIME: Final = _AnyTime()

DateCheck = ActiveAt | _AnyTime

#: The date columns a range may be asked of (in the chunks table).
RANGE_COLUMNS: Final = ("effective", "created", "modified")


@dataclass(frozen=True)
class DateRange:
    """Chunk rows of ``column`` from ``at_least`` (included) to ``before``
    (excluded); an end that is None is open. A row without a date always
    matches: it is never left out by a range."""

    column: str
    at_least: datetime | None
    before: datetime | None

    def __post_init__(self) -> None:
        # The column is written into the filter by name.
        if self.column not in RANGE_COLUMNS:
            raise ValueError(f"no range on {self.column!r}")
        if self.at_least is None and self.before is None:
            raise ValueError("a range needs one end at least")
        for name in ("at_least", "before"):
            value = getattr(self, name)
            if value is not None:
                require_aware(name, value)


@dataclass(frozen=True)
class Predicate:
    site_id: str
    acl: Acl
    dates: DateCheck
    #: None: any uid. An empty tuple matches nothing.
    uids: tuple[str, ...] | None = None
    #: Ranges of dates, for the chunks table only.
    ranges: tuple[DateRange, ...] = ()

    def __post_init__(self) -> None:
        if not self.site_id:
            raise ValueError("Predicate.site_id must not be empty")
        if not isinstance(self.acl, Tokens | _Unrestricted):
            raise TypeError("Predicate.acl must be Tokens or UNRESTRICTED")
        if not isinstance(self.dates, ActiveAt | _AnyTime):
            raise TypeError("Predicate.dates must be ActiveAt or ANY_TIME")
        if self.uids is not None and not isinstance(self.uids, tuple):
            raise TypeError("Predicate.uids must be a tuple or None")
        if not isinstance(self.ranges, tuple) or not all(
            isinstance(item, DateRange) for item in self.ranges
        ):
            raise TypeError("Predicate.ranges must be a tuple of DateRange")


def quote_literal(value: str) -> str:
    """Quote a string for a LanceDB filter: single quotes, doubled inside."""
    if not isinstance(value, str):
        raise TypeError(f"only strings are quoted, not {type(value).__name__}")
    return "'" + value.replace("'", "''") + "'"


#: How a point in time is written in a filter: UTC, microseconds, an
#: explicit offset (the form the version spike checked, plus microseconds).
TIMESTAMP_LITERAL_FORMAT = "%Y-%m-%dT%H:%M:%S.%f+00:00"


def timestamp_literal(value: datetime) -> str:
    """``value`` as a filter literal; the filter only resolves timestamps
    written as ``timestamp '...'``."""
    require_aware("value", value)
    return f"timestamp '{value.astimezone(UTC).strftime(TIMESTAMP_LITERAL_FORMAT)}'"


def compile_predicate(predicate: Predicate) -> str:
    """The LanceDB filter for ``predicate`` on a documents table."""
    if predicate.ranges:
        # The full-text side hands every hit to the catalog, which applies
        # the dates; it has nothing to gain from a range.
        raise ValueError("ranges of dates are for the chunks table only")
    return " AND ".join(_clauses(predicate, tombstones=True))


def compile_chunk_predicate(
    predicate: Predicate, *, columns: Collection[str] | None = None
) -> str:
    """The LanceDB filter for ``predicate`` on a chunks table.

    The same clauses as for documents, without the one on ``is_deleted``:
    a chunks table has no tombstones (the chunks of a deleted document are
    removed). Given the ``columns`` of the table, a range of a column it
    does not have (a table made before the dates) is left out: its rows
    have no date, and a range never leaves out a row without one.
    """
    return " AND ".join(_clauses(predicate, tombstones=False, columns=columns))


def _clauses(
    predicate: Predicate,
    *,
    tombstones: bool,
    columns: Collection[str] | None = None,
) -> list[str]:
    clauses = [f"site_id = {quote_literal(predicate.site_id)}"]
    if tombstones:
        clauses.append("is_deleted = false")
    if isinstance(predicate.acl, Tokens):
        tokens = ", ".join(quote_literal(token) for token in predicate.acl.values)
        clauses.append(f"array_has_any(allowed_roles_and_users, [{tokens}])")
    if isinstance(predicate.dates, ActiveAt):
        now = timestamp_literal(predicate.dates.now)
        clauses.append(f"(effective IS NULL OR effective <= {now})")
        clauses.append(f"(expires IS NULL OR expires > {now})")
    for item in predicate.ranges:
        if columns is not None and item.column not in columns:
            continue
        if item.at_least is not None:
            low = timestamp_literal(item.at_least)
            clauses.append(f"({item.column} IS NULL OR {item.column} >= {low})")
        if item.before is not None:
            high = timestamp_literal(item.before)
            clauses.append(f"({item.column} IS NULL OR {item.column} < {high})")
    if predicate.uids is not None:
        if predicate.uids:
            uids = ", ".join(quote_literal(uid) for uid in predicate.uids)
            clauses.append(f"uid IN ({uids})")
        else:
            # Leaving the clause out would match every uid.
            clauses.append("false")
    return clauses


def predicate_matches(predicate: Predicate, row: Mapping[str, object]) -> bool:
    """Whether a documents row matches ``predicate``, with the same meaning
    as ``compile_predicate``."""
    if predicate.ranges:
        raise ValueError("ranges of dates are for the chunks table only")
    return not row["is_deleted"] and chunk_predicate_matches(predicate, row)


def chunk_predicate_matches(predicate: Predicate, row: Mapping[str, object]) -> bool:
    """Whether a chunks row matches ``predicate``, with the same meaning as
    ``compile_chunk_predicate``."""
    if row["site_id"] != predicate.site_id:
        return False
    if isinstance(predicate.acl, Tokens):
        tokens = row["allowed_roles_and_users"]
        assert isinstance(tokens, list | tuple)
        if not set(tokens) & set(predicate.acl.values):
            return False
    if isinstance(predicate.dates, ActiveAt):
        now = predicate.dates.now
        effective = row["effective"]
        expires = row["expires"]
        assert effective is None or isinstance(effective, datetime)
        assert expires is None or isinstance(expires, datetime)
        if effective is not None and not effective <= now:
            return False
        if expires is not None and not expires > now:
            return False
    for item in predicate.ranges:
        # A row of a table without the column has no date.
        value = row.get(item.column)
        assert value is None or isinstance(value, datetime)
        if value is None:
            continue
        if item.at_least is not None and not value >= item.at_least:
            return False
        if item.before is not None and not value < item.before:
            return False
    return predicate.uids is None or row["uid"] in predicate.uids


def older_copies_clause(
    cutoffs: Mapping[str, datetime], generations: Mapping[str, str]
) -> str:
    """The rows of each uid stored before its repaired row: the copies a
    duplicate repair deletes. Only copies no newer than the repaired row:
    a row another writer stored meanwhile with a newer generation stays,
    whatever the clocks of the two writers say."""
    if not cutoffs:
        raise ValueError("there are no copies to delete")
    return " OR ".join(
        f"(uid = {quote_literal(uid)} AND indexed_at < {timestamp_literal(cutoff)}"
        f" AND generation <= {quote_literal(generations[uid])})"
        for uid, cutoff in sorted(cutoffs.items())
    )
