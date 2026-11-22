"""The search route of the chunks table, read from its committed indexes,
and the page cut from a fixed number of candidates."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from collective.lancedb.backend import vector_index
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.vector_index import Route
from collective.lancedb.backend.vector_index import VectorIndexUnreadable
from collective.lancedb.backend.vector_index import apply_route
from collective.lancedb.backend.vector_index import index_page
from collective.lancedb.backend.vector_index import vector_route


def config(
    index_type: str = "IvfSq",
    metric: Any = "COSINE",
    columns: Any = ("vector",),
    details: Any = None,
) -> Any:
    return SimpleNamespace(
        index_type=index_type,
        columns=list(columns) if isinstance(columns, tuple) else columns,
        index_details={"metric_type": metric} if details is None else details,
        index_uuid="u-1",
        num_segments=1,
        num_indexed_rows=10,
        num_unindexed_rows=0,
    )


class Handle:
    def __init__(self, *configs: Any, error: BaseException | None = None) -> None:
        self.configs = configs
        self.error = error

    def list_indices(self) -> list[Any]:
        if self.error is not None:
            raise self.error
        return list(self.configs)


@pytest.fixture(autouse=True)
def forget_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vector_index, "_warned", set())


def test_no_vector_index_is_the_flat_scan() -> None:
    scalar = config(index_type="BTree", columns=("uid",), details={})
    assert vector_route(Handle(), "t") is Route.FLAT
    assert vector_route(Handle(scalar), "t") is Route.FLAT


def test_an_ivfsq_cosine_index_is_used() -> None:
    assert vector_route(Handle(config()), "t") is Route.INDEX
    assert vector_route(Handle(config(metric="cosine")), "t") is Route.INDEX


@pytest.mark.parametrize(
    "found",
    [
        config(index_type="IvfFlat"),
        config(metric="L2"),
        config(details="not a dict"),
        config(details={}),
        config(index_type="SomethingNew"),
        config(columns="vector"),
    ],
    ids=[
        "other_type",
        "other_distance",
        "details",
        "no_metric",
        "unknown_type",
        "columns",
    ],
)
def test_another_or_unknown_index_is_bypassed(found: Any) -> None:
    # The answer stays right (every matching row is compared); refusing
    # would stop every vector search when the metadata changes shape.
    assert vector_route(Handle(found), "t") is Route.BYPASS


def test_an_unreadable_list_of_indexes_is_refused() -> None:
    with pytest.raises(VectorIndexUnreadable) as caught:
        vector_route(Handle(error=RuntimeError("io")), "t")
    assert isinstance(caught.value, BackendReadError)


def test_a_bypass_is_logged_once_per_table_and_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=vector_index.__name__):
        for _ in range(3):
            vector_route(Handle(config(metric="L2")), "t")
        vector_route(Handle(config(metric="L2")), "other")
        vector_route(Handle(config(index_type="IvfFlat")), "t")
    assert len([r for r in caplog.records if r.name == vector_index.__name__]) == 3


class Builder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> Builder:
            self.calls.append((name, args))
            return self

        return call


def test_the_arguments_of_each_route() -> None:
    assert apply_route(Builder(), Route.FLAT).calls == []
    assert apply_route(Builder(), Route.BYPASS).calls == [("bypass_vector_index", ())]
    used = dict(apply_route(Builder(), Route.INDEX).calls)
    # No upper bound on the partitions searched: a narrow ACL still fills
    # the page. The distances are those of the stored vectors.
    assert used == {
        "minimum_nprobes": (20,),
        "maximum_nprobes": (0,),
        "refine_factor": (1,),
    }
    assert "fast_search" not in used


def row(uid: str, index: int = 0) -> dict[str, Any]:
    return {
        "uid": uid,
        "generation": "0" * 16,
        "chunk_index": index,
        "source_start": 0,
        "source_end": 1,
        "body_version": None,
        "body_contract": None,
    }


def scored(count: int) -> list[tuple[float, dict[str, Any]]]:
    # Given in no order; distances repeat to try the tie rule.
    return [(float((n * 7) % count // 2), row(f"u{n:03d}")) for n in range(count)]


def test_pages_cut_from_the_same_candidates_do_not_overlap() -> None:
    rows = scored(30)
    whole = [hit.uid for hit in index_page(rows, limit=25, offset=0, depth=25).hits]
    pages: list[str] = []
    for offset in range(0, 25, 4):
        pages.extend(
            hit.uid for hit in index_page(rows, limit=4, offset=offset, depth=25).hits
        )
    assert pages == whole[: len(pages)] and len(pages) == len(set(pages)) == 25


def test_exhausted_only_when_every_matching_row_came_back() -> None:
    # Fewer rows than depth + 1: every matching row was seen.
    short = scored(10)
    assert index_page(short, limit=5, offset=0, depth=25).exhausted is False
    assert index_page(short, limit=5, offset=5, depth=25).exhausted is True
    # depth + 1 rows: the candidates were cut; the depth is no table end.
    full = scored(26)
    assert index_page(full, limit=5, offset=20, depth=25).exhausted is False
    beyond = index_page(full, limit=10, offset=20, depth=25)
    assert [hit.uid for hit in beyond.hits] == [
        hit.uid for hit in index_page(full, limit=25, offset=0, depth=25).hits[20:]
    ]
    assert beyond.exhausted is False
    assert index_page(full, limit=5, offset=30, depth=25).hits == ()


def test_an_index_search_always_asks_for_the_same_rows() -> None:
    from collective.lancedb.backend.vector_index import DEPTH
    from collective.lancedb.backend.vector_index import wanted_rows

    for offset, limit in ((0, 1), (0, 303), (606, 303), (1200, 600)):
        assert wanted_rows(Route.INDEX, limit=limit, offset=offset) == DEPTH + 1
        assert wanted_rows(Route.FLAT, limit=limit, offset=offset) == offset + limit + 1
        assert (
            wanted_rows(Route.BYPASS, limit=limit, offset=offset) == offset + limit + 1
        )


def test_a_conflict_while_reading_the_indexes_goes_up() -> None:
    from ZODB.POSException import ConflictError

    with pytest.raises(ConflictError):
        vector_route(Handle(error=ConflictError()), "t")


def test_a_conflict_while_making_the_index_goes_up() -> None:
    from ZODB.POSException import ConflictError

    class Table:
        def list_indices(self) -> list[Any]:
            return [config()]

        def count_rows(self) -> int:
            return 10

        def create_index(self, *args: Any, **kwargs: Any) -> None:
            raise ConflictError()

        def checkout_latest(self) -> None:
            raise AssertionError("not reached")

    with pytest.raises(ConflictError):
        vector_index.build_vector_index(Table())


class BuildTable:
    """A table whose list of indexes, creation and refresh are scripted."""

    def __init__(
        self, lists: list[Any], *, create: BaseException | None = None
    ) -> None:
        self.lists = list(lists)
        self.create = create
        self.refresh: BaseException | None = None

    def list_indices(self) -> list[Any]:
        found = self.lists.pop(0)
        if isinstance(found, BaseException):
            raise found
        return found

    def count_rows(self) -> int:
        return 10**6

    def create_index(self, *args: Any, **kwargs: Any) -> None:
        if self.create is not None:
            raise self.create

    def checkout_latest(self) -> None:
        if self.refresh is not None:
            raise self.refresh


def with_uuid(uuid: str) -> list[Any]:
    found = config()
    found.index_uuid = uuid
    return [found]


def test_a_conflict_while_refreshing_after_the_build_goes_up() -> None:
    from ZODB.POSException import ConflictError

    table = BuildTable([with_uuid("a"), with_uuid("b")])
    table.refresh = ConflictError()
    with pytest.raises(ConflictError):
        vector_index.build_vector_index(table)


def test_an_unreadable_list_then_a_failed_build_is_no_success() -> None:
    # The old index was there all along: reading it afterwards proves
    # nothing was made.
    table = BuildTable([RuntimeError("io"), with_uuid("old")], create=RuntimeError("x"))
    assert vector_index.build_vector_index(table) == "RuntimeError"


def test_an_unreadable_list_does_not_stop_a_build_that_completes() -> None:
    table = BuildTable([RuntimeError("io"), with_uuid("new")])
    assert vector_index.build_vector_index(table) in ("created", "retrained")


def test_an_index_that_cannot_be_seen_afterwards_is_no_success() -> None:
    table = BuildTable([with_uuid("old"), RuntimeError("io")])
    assert vector_index.build_vector_index(table) == "not_committed"
    failed = BuildTable([[], RuntimeError("io")], create=RuntimeError("x"))
    assert vector_index.build_vector_index(failed) == "RuntimeError"


def test_a_new_index_seen_after_a_failed_call_is_a_success() -> None:
    table = BuildTable([with_uuid("old"), with_uuid("new")], create=RuntimeError("x"))
    assert vector_index.build_vector_index(table) == "retrained"
    table = BuildTable([[], with_uuid("new")], create=RuntimeError("x"))
    assert vector_index.build_vector_index(table) == "created"
