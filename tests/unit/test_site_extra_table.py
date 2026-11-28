"""Readers take up a table the writer publishes no version of: the chunks
table of vector search (spec 09 6.5)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from collective.lancedb.backend import shared
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.freshness import Freshness
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.site import SearchHandle
from collective.lancedb.site import refresh_extra_table

SITE = "/plone"


@pytest.fixture(autouse=True)
def fresh_tracker() -> Iterator[None]:
    shared.reset_backend()
    yield
    shared.reset_backend()


@pytest.fixture
def backend() -> FakeBackend:
    found = FakeBackend()
    found.ensure_table(documents_table_name(SITE))
    found.ensure_chunks_table(chunks_table_name(SITE), 4)
    return found


def handle_of(backend: FakeBackend) -> SearchHandle:
    freshness = Freshness(
        table=documents_table_name(SITE),
        opened=0,
        epoch=None,
        published=None,
        state="current",
        behind_since=None,
        lag_seconds=None,
        last_refresh_at=None,
    )
    return SearchHandle(backend, documents_table_name(SITE), SITE, freshness)


def counting(backend: FakeBackend) -> list[Any]:
    calls: list[Any] = []
    real = backend.refresh

    def refresh(table: Any) -> int:
        calls.append(table)
        return real(table)

    backend.refresh = refresh  # type: ignore[method-assign]
    return calls


def test_extra_table_is_refreshed_without_a_published_version(
    backend: FakeBackend,
) -> None:
    chunks = chunks_table_name(SITE)
    calls = counting(backend)
    found = refresh_extra_table(handle_of(backend), chunks, now=100.0)
    assert calls == [chunks]
    assert found.published is None
    assert found.opened == backend.version(chunks)
    # Within the interval, the handle is kept.
    refresh_extra_table(handle_of(backend), chunks, now=100.5)
    assert calls == [chunks]
    refresh_extra_table(handle_of(backend), chunks, now=100.0 + 31)
    assert calls == [chunks, chunks]


def test_extra_table_is_tracked_apart_from_the_documents_table(
    backend: FakeBackend,
) -> None:
    chunks = chunks_table_name(SITE)
    refresh_extra_table(handle_of(backend), chunks, now=100.0)
    assert shared.freshness_tracker().report(chunks) is not None
    assert shared.freshness_tracker().report(documents_table_name(SITE)) is None


def test_missing_extra_table_is_not_created(backend: FakeBackend) -> None:
    other = chunks_table_name("/other")
    with pytest.raises(TableMissing):
        refresh_extra_table(handle_of(backend), other, now=100.0)
    assert not backend.table_exists(other)


def test_extra_table_is_taken_up_every_30_seconds_only(backend: FakeBackend) -> None:
    # The writer publishes no version of it: checking at every search would
    # cost readers a version check each second (spec 09 6.5).
    chunks = chunks_table_name(SITE)
    calls = counting(backend)
    first = refresh_extra_table(handle_of(backend), chunks, now=100.0)
    for later in (101.0, 102.5, 129.9):
        assert refresh_extra_table(handle_of(backend), chunks, now=later) == first
    assert calls == [chunks]
    refresh_extra_table(handle_of(backend), chunks, now=130.0)
    assert calls == [chunks, chunks]


def test_missing_extra_table_is_looked_for_again_at_once(backend: FakeBackend) -> None:
    chunks = chunks_table_name("/other")
    with pytest.raises(TableMissing):
        refresh_extra_table(handle_of(backend), chunks, now=100.0)
    backend.ensure_chunks_table(chunks, 4)
    found = refresh_extra_table(handle_of(backend), chunks, now=101.0)
    assert found.opened == backend.version(chunks)
