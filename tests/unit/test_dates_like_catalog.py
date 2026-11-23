"""The dates of a row are the instants the catalog's ``DateIndex`` reads,
whatever the server's time zone and the index's setting for naive values.

Each case runs in a process of its own: ``DateTime`` and the index read the
local time zone of the process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC
from datetime import date
from datetime import datetime

import pytest

from collective.lancedb.catalog.dates import utc_like_catalog

ZONES = ["Asia/Tokyo", "America/New_York", "UTC"]

SCRIPT = r"""
import datetime as dt
import json
import sys

from DateTime import DateTime
from Products.PluginIndexes.DateIndex.DateIndex import DateIndex

from collective.lancedb.indexing.plone import _date

def minute(found):
    if found is None:
        return None
    return (((found.year * 12 + found.month) * 31 + found.day) * 24
            + found.hour) * 60 + found.minute

values = {
    "slash string": lambda: DateTime("2026/11/23 10:00"),
    "dash string": lambda: DateTime("2026-11-23 10:00"),
    "with a zone": lambda: DateTime("2026-11-23 10:00 GMT+9"),
    "today-1 ISO": lambda: DateTime((DateTime("2026/11/24 10:00") - 1).ISO()),
    "server local parts": lambda: DateTime(2026, 11, 23, 10, 0),
    "DateTime(naive datetime)": lambda: DateTime(dt.datetime(2026, 11, 23, 10, 0)),
    "bare naive datetime": lambda: dt.datetime(2026, 11, 23, 10, 0),
    "aware datetime": lambda: dt.datetime(
        2026, 11, 23, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5))
    ),
    "seconds kept apart": lambda: DateTime("2026-11-23 10:00:59 GMT+0"),
    # New York's hour repeated when daylight time ends, and the hour
    # skipped when it starts: elsewhere, ordinary values.
    "repeated hour, fold 0": lambda: dt.datetime(2026, 11, 1, 1, 30, fold=0),
    "repeated hour, fold 1": lambda: dt.datetime(2026, 11, 1, 1, 30, fold=1),
    "skipped hour": lambda: dt.datetime(2026, 3, 8, 2, 30),
}
out = []
for local in (True, False):
    index = DateIndex("effective")
    index.index_naive_time_as_local = local
    for label, make in values.items():
        row = minute(_date(make(), local))
        catalog = index._convert(make())
        out.append([local, label, row, catalog])
json.dump(out, sys.stdout)
"""


def run_in_zone(zone: str) -> list[list[object]]:
    env = dict(os.environ, TZ=zone)
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    found: list[list[object]] = json.loads(done.stdout)
    return found


@pytest.mark.parametrize("zone", ZONES)
def test_a_rows_date_is_the_catalogs_minute(zone: str) -> None:
    rows = run_in_zone(zone)
    assert len(rows) == 24
    differ = [row for row in rows if row[2] != row[3]]
    assert differ == []


def test_a_naive_datetime_is_no_date_while_the_setting_is_unknown() -> None:
    naive = datetime(2026, 11, 23, 10, 0)
    assert utc_like_catalog(naive, None) is None
    # Values that say their zone do not need the setting.
    aware = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    assert utc_like_catalog(aware, None) == aware
    assert utc_like_catalog(date(2026, 11, 23), None) == datetime(
        2026, 11, 23, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "value",
    [None, "", "not a date", True, datetime(1000, 1, 1), datetime(2500, 1, 1)],
)
def test_values_the_catalog_would_not_date_are_no_date(value: object) -> None:
    assert utc_like_catalog(value, True) is None


def test_dexteritys_markers_are_no_date() -> None:
    from plone.dexterity.content import CEILING_DATE
    from plone.dexterity.content import FLOOR_DATE

    assert utc_like_catalog(FLOOR_DATE, True) is None
    assert utc_like_catalog(CEILING_DATE, True) is None


class Catalog:
    def __init__(self, **indexes: object) -> None:
        self._catalog = type("Inner", (), {"indexes": indexes})()


def test_the_setting_is_read_from_the_date_index_of_the_column() -> None:
    from Products.PluginIndexes.DateIndex.DateIndex import DateIndex
    from Products.PluginIndexes.FieldIndex.FieldIndex import FieldIndex

    from collective.lancedb.catalog.dates import naive_as_local

    as_utc = DateIndex("expires")
    as_utc.index_naive_time_as_local = False
    catalog = Catalog(
        effective=DateIndex("effective"), expires=as_utc, other=FieldIndex("other")
    )
    assert naive_as_local(catalog, "effective") is True
    assert naive_as_local(catalog, "expires") is False
    # Not a date index, or none: not known.
    assert naive_as_local(catalog, "other") is None
    assert naive_as_local(catalog, "missing") is None
    assert naive_as_local(object(), "effective") is None


def test_a_session_reads_the_settings_once_a_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing import plone

    calls: list[object] = []

    def settings(catalog: object) -> dict[str, bool | None]:
        calls.append(catalog)
        return {"effective": True, "expires": True}

    monkeypatch.setattr(plone, "naive_settings", settings)
    session = plone.PloneSession(None, "site", None, None, None)  # type: ignore[arg-type]
    catalog = object()
    assert session._naive(catalog) == session._naive(catalog)
    assert calls == [catalog]
