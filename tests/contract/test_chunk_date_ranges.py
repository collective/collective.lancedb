"""Ranges of dates on the chunks table: the same answers from every
backend, rows without a date kept."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import DateRange
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import FilterColumns

from .test_chunks import X
from .test_chunks import chunk_set
from .test_chunks import chunks  # noqa: F401
from .test_chunks import hits

ROWS = {
    "before": datetime(2026, 11, 23, 9, 59, 59, tzinfo=UTC),
    "first": datetime(2026, 11, 23, 10, 0, 0, tzinfo=UTC),
    "last": datetime(2026, 11, 23, 10, 30, 59, 999000, tzinfo=UTC),
    "after": datetime(2026, 11, 23, 10, 31, 0, tzinfo=UTC),
    # Half of the table without a date.
    "none-1": None,
    "none-2": None,
    "none-3": None,
    "none-4": None,
}


def fill(harness: Any, table: Any) -> None:
    harness.write(*(harness.record(uid) for uid in ROWS))
    harness.backend.replace_chunk_sets(
        table,
        harness.table,
        [
            chunk_set(
                harness,
                uid,
                1,
                [X],
                filters=FilterColumns(("Anonymous",), effective, None),
            )
            for uid, effective in ROWS.items()
        ],
    )


def found(harness: Any, table: Any, *ranges: DateRange) -> set[str]:
    predicate = Predicate(harness.site_id, UNRESTRICTED, ANY_TIME, ranges=ranges)
    return {hit.uid for hit in hits(harness, table, X, predicate)}


NONE = {"none-1", "none-2", "none-3", "none-4"}


def test_a_range_keeps_its_rows_and_those_without_a_date(
    harness: Any,
    chunks: Any,  # noqa: F811
) -> None:
    fill(harness, chunks)
    item = DateRange(
        "effective",
        datetime(2026, 11, 23, 10, 0, tzinfo=UTC),
        datetime(2026, 11, 23, 10, 31, tzinfo=UTC),
    )
    assert found(harness, chunks, item) == {"first", "last"} | NONE


def test_open_ends(harness: Any, chunks: Any) -> None:  # noqa: F811
    fill(harness, chunks)
    since = DateRange("effective", datetime(2026, 11, 23, 10, 0, tzinfo=UTC), None)
    assert found(harness, chunks, since) == {"first", "last", "after"} | NONE
    until = DateRange("effective", None, datetime(2026, 11, 23, 10, 0, tzinfo=UTC))
    assert found(harness, chunks, until) == {"before"} | NONE
