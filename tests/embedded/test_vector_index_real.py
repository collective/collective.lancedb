"""The approximate index of the chunks table on a real LanceDB directory:
made by the action, used by the search, and the guards of the search
kept on it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import lancedb
import numpy as np
import pyarrow as pa
import pytest

from collective.lancedb.backend import embedded as embedded_module
from collective.lancedb.backend import vector_index
from collective.lancedb.backend.chunks import chunk_row
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.vector_index import Route
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.search import collect_vector

pytestmark = pytest.mark.lancedb

SITE = "/site"
CHUNKS = chunks_table_name(SITE)
DIM = 16
EVERYTHING = Predicate(SITE, UNRESTRICTED, ANY_TIME)
GEN = "0" * 15 + "1"


def unit(a: np.ndarray) -> np.ndarray:
    return a / np.linalg.norm(a, axis=1, keepdims=True)


class Table:
    """A chunks table of synthetic documents (1 to ``chunks`` chunks each,
    near one of a few centres) behind a real backend."""

    def __init__(
        self, path: Path, docs: int, *, dim: int = DIM, chunks: int = 3, seed: int = 7
    ) -> None:
        self.rng = np.random.default_rng(seed)
        self.dim = dim
        self.centres = unit(self.rng.normal(size=(40, dim)))
        self.backend = EmbeddedBackend(path)
        self.backend.ensure_chunks_table(CHUNKS, dim)
        self.raw = lancedb.connect(str(path)).open_table(CHUNKS)
        self.next = 0
        self.versions: dict[str, int] = {}
        #: (uid, chunk) -> stored vector; uid -> ACL tokens.
        self.vectors: dict[tuple[str, int], np.ndarray] = {}
        self.acls: dict[str, tuple[str, ...]] = {}
        self.add(docs, chunks=chunks)

    def add(
        self, docs: int, *, chunks: int = 3, near: np.ndarray | None = None
    ) -> None:
        rows = []
        for _ in range(docs):
            uid = f"u{self.next:06d}"
            n = self.next
            self.next += 1
            acl = ["Anonymous"]
            if n % 100 == 0:
                acl.append("narrow")
            if n % 2000 == 0:
                acl.append("tiny")
            total = int(self.rng.integers(1, chunks + 1))
            centre = self.centres[int(self.rng.integers(0, len(self.centres)))]
            base = centre if near is None else near
            vectors = unit(base + 0.3 * self.rng.normal(size=(total, self.dim)))
            self.versions[uid] = 1
            self.acls[uid] = tuple(acl)
            for index, vector in enumerate(vectors):
                self.vectors[(uid, index)] = vector
                rows.append(
                    chunk_row(
                        SITE,
                        ChunkRow(
                            uid,
                            GEN,
                            index,
                            index * 10,
                            index * 10 + 5,
                            [float(x) for x in vector],
                            FilterColumns(tuple(acl), None, None),
                            body_version=1,
                            body_contract=BODY_CONTRACT,
                            chunk_total=total,
                        ),
                    )
                )
        # The table may have been made again since (an overwrite).
        self.raw.checkout_latest()
        self.raw.add(pa.Table.from_pylist(rows, schema=self.raw.schema))
        self.backend.refresh(CHUNKS)

    def query(self) -> list[float]:
        centre = self.centres[int(self.rng.integers(0, len(self.centres)))]
        return [
            float(x)
            for x in unit((centre + 0.3 * self.rng.normal(size=self.dim))[None])[0]
        ]


@pytest.fixture
def low_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vector_index, "MIN_ROWS", 1_000)


@pytest.fixture
def table(tmp_path: Path, low_threshold: None) -> Iterator[Table]:
    found = Table(tmp_path / "db", 1_500)
    yield found
    found.backend.close()


@pytest.fixture
def routes(monkeypatch: pytest.MonkeyPatch) -> list[Route]:
    seen: list[Route] = []
    original = vector_index.apply_route

    def spy(builder: Any, route: Route) -> Any:
        seen.append(route)
        return original(builder, route)

    monkeypatch.setattr(vector_index, "apply_route", spy)
    return seen


def acl(*tokens: str) -> Predicate:
    return Predicate(SITE, Tokens(tuple(tokens)), ANY_TIME)


def test_the_action_makes_and_remakes_the_index(table: Table) -> None:
    backend = table.backend
    assert backend.vector_index_state(CHUNKS) is None
    assert backend.build_vector_index(CHUNKS) == "created"
    state = backend.vector_index_state(CHUNKS)
    assert state is not None
    assert (state.index_type, state.distance) == ("IvfSq", "cosine")
    assert state.indexed_rows == backend.count_chunks(CHUNKS)
    assert backend.build_vector_index(CHUNKS) == "retrained"


def test_no_index_below_the_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = Table(tmp_path / "db", 200)
    monkeypatch.setattr(
        vector_index, "MIN_ROWS", small.backend.count_chunks(CHUNKS) + 1
    )
    assert small.backend.build_vector_index(CHUNKS) == "below_threshold"
    assert small.backend.vector_index_state(CHUNKS) is None
    monkeypatch.setattr(vector_index, "MIN_ROWS", small.backend.count_chunks(CHUNKS))
    assert small.backend.build_vector_index(CHUNKS) == "created"
    small.backend.close()


def test_the_search_uses_the_index_once_made(table: Table, routes: list[Route]) -> None:
    query = table.query()
    flat = table.backend.search_vector(CHUNKS, EVERYTHING, query, limit=10)
    table.backend.build_vector_index(CHUNKS)
    indexed = table.backend.search_vector(CHUNKS, EVERYTHING, query, limit=10)
    assert routes == [Route.FLAT, Route.INDEX]
    assert len(indexed.hits) == 10 and indexed.exhausted is False
    # The same kind of answer, with the distances of the stored vectors.
    assert type(indexed.hits[0]) is type(flat.hits[0])
    assert indexed.hits[0].uid == flat.hits[0].uid
    assert abs(indexed.hits[0].distance - flat.hits[0].distance) < 1e-4


def test_rows_added_after_the_index_are_found(table: Table) -> None:
    table.backend.build_vector_index(CHUNKS)
    far = unit(table.rng.normal(size=(1, DIM)))[0]
    table.add(1, chunks=1, near=far * 50)
    newest = f"u{table.next - 1:06d}"
    found = table.backend.search_vector(
        CHUNKS, EVERYTHING, [float(x) for x in far], limit=3
    )
    assert found.hits[0].uid == newest


def test_a_narrow_acl_gets_its_rows_only_and_a_tiny_one_gets_all(table: Table) -> None:
    table.backend.build_vector_index(CHUNKS)
    for _ in range(5):
        query = table.query()
        narrow = table.backend.search_vector(CHUNKS, acl("narrow"), query, limit=20)
        # More rows are visible than asked for: the page is full, however
        # few partitions hold them.
        assert len(narrow.hits) == 20
        assert all(int(hit.uid[1:]) % 100 == 0 for hit in narrow.hits)
    visible = table.raw.count_rows("array_has_any(allowed_roles_and_users, ['tiny'])")
    tiny = table.backend.search_vector(CHUNKS, acl("tiny"), table.query(), limit=100)
    assert len(tiny.hits) == visible and tiny.exhausted is True
    assert all(int(hit.uid[1:]) % 2000 == 0 for hit in tiny.hits)


def test_pages_of_one_query_do_not_overlap(table: Table) -> None:
    table.backend.build_vector_index(CHUNKS)
    query = table.query()
    whole = table.backend.search_vector(CHUNKS, EVERYTHING, query, limit=60).hits
    pages = []
    for offset in range(0, 60, 7):
        pages.extend(
            table.backend.search_vector(
                CHUNKS, EVERYTHING, query, limit=7, offset=offset
            ).hits
        )
    assert [(h.uid, h.chunk_index) for h in pages[:60]] == [
        (h.uid, h.chunk_index) for h in whole
    ]


@pytest.mark.parametrize(
    ("behaviour", "result"),
    [
        ("commit_then_fail", "created"),
        ("fail", "RuntimeError"),
        ("nothing", "not_committed"),
    ],
)
def test_the_result_is_what_the_table_says(
    table: Table, monkeypatch: pytest.MonkeyPatch, behaviour: str, result: str
) -> None:
    handle = table.backend._writer(CHUNKS)
    original = type(handle).create_index

    def create_index(self: Any, *args: Any, **kwargs: Any) -> Any:
        if behaviour == "commit_then_fail":
            original(self, *args, **kwargs)
        if behaviour != "nothing":
            raise RuntimeError("after the commit, or instead of it")
        return None

    monkeypatch.setattr(type(handle), "create_index", create_index)
    assert table.backend.build_vector_index(CHUNKS) == result


def test_an_index_that_cannot_be_read_is_made_again(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    table.backend.build_vector_index(CHUNKS)
    handle = table.backend._writer(CHUNKS)
    original = type(handle).list_indices
    calls = [0]

    def list_indices(self: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("metadata of another shape")
        return original(self)

    monkeypatch.setattr(type(handle), "list_indices", list_indices)
    assert table.backend.build_vector_index(CHUNKS) in ("created", "retrained")
    assert table.backend.vector_index_state(CHUNKS) is not None


def test_the_route_is_decided_again_on_a_new_handle(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    table.backend.build_vector_index(CHUNKS)
    seen: list[Any] = []
    original = vector_index.vector_route

    def route(handle: Any, name: str) -> Route:
        seen.append(handle)
        if len(seen) == 1:
            raise RuntimeError("files vanished")
        return original(handle, name)

    monkeypatch.setattr(vector_index, "vector_route", route)
    monkeypatch.setattr(embedded_module, "is_file_vanished", lambda exc: True)
    found = table.backend.search_vector(CHUNKS, EVERYTHING, table.query(), limit=5)
    assert len(found.hits) == 5
    assert len(seen) == 2 and seen[0] is not seen[1]


class Catalog:
    def __init__(self, refused: set[str]) -> None:
        self.refused = refused

    def allow_inactive(self, query: Any) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        return [
            SimpleNamespace(UID=uid) for uid in query["UID"] if uid not in self.refused
        ]


def test_the_guards_of_the_search_hold_on_the_index(table: Table) -> None:
    table.backend.build_vector_index(CHUNKS)
    query = table.query()
    nearest = table.backend.search_vector(CHUNKS, EVERYTHING, query, limit=3).hits
    stale, refused, kept = nearest[0].uid, nearest[1].uid, nearest[2].uid
    assert len({stale, refused, kept}) == 3
    versions = dict(table.versions)
    versions[stale] = 2  # its chunks are of an older body
    found = collect_vector(
        table.backend,
        FinalAuthorizer(Catalog({refused})),
        CHUNKS,
        EVERYTHING,
        query=query,
        filters={},
        wanted=20,
        current=CurrentVersions(versions=versions, contract=BODY_CONTRACT),
    )
    uids = [hit.uid for hit in found.hits]
    assert stale not in uids and refused not in uids
    assert kept in uids


# -- the quality of the index's answer (the criteria fixed before measuring) --


def _chunk_recall(truth: list[Any], got: list[Any]) -> float | None:
    if not truth:
        return None if not got else -1.0
    keys = {(h.uid, h.chunk_index) for h in truth}
    last = truth[-1].distance
    mine = got[: len(truth)]
    good = sum(
        1 for h in mine if (h.uid, h.chunk_index) in keys or h.distance <= last + 1e-6
    )
    return min(good, len(truth)) / len(truth)


def _documents(hits: list[Any], k: int) -> list[tuple[str, float]]:
    best: dict[str, float] = {}
    for hit in hits:
        best.setdefault(hit.uid, hit.distance)
    return sorted(best.items(), key=lambda item: (item[1], item[0]))[:k]


def _doc_recall(truth_hits: list[Any], got_hits: list[Any]) -> float | None:
    truth = _documents(truth_hits, 101)
    if not truth:
        return None if not got_hits else -1.0
    keys = {uid for uid, _ in truth}
    last = truth[-1][1]
    mine = _documents(got_hits, len(truth))
    good = sum(1 for uid, d in mine if uid in keys or d <= last + 1e-6)
    return min(good, len(truth)) / len(truth)


@pytest.mark.slow
@pytest.mark.isolated
def test_the_index_meets_the_quality_criteria(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Near the threshold, as a site that just reached it; the vectors of the
    # model's dimension. The product's path: the fixed number of candidates.
    # At this size the index has fewer partitions than the search probes at
    # least, so every partition is searched and nothing is approximated
    # beyond the quantization, which the refine step undoes: this guards the
    # route (the index used, the candidates, the stored distances, the
    # ACL), not the quality of an approximated answer.
    big = Table(tmp_path / "db", 3_200, dim=384, chunks=20, seed=11)
    assert 30_000 <= big.backend.count_chunks(CHUNKS) < 40_000
    queries = [big.query() for _ in range(10)]
    real_apply = vector_index.apply_route
    used: list[Route] = []

    def spy(builder: Any, route: Route) -> Any:
        used.append(route)
        return real_apply(builder, route)

    monkeypatch.setattr(vector_index, "apply_route", spy)
    measured_values: dict[str, Any] = {}
    # The training is not seeded: two indexes trained apart must both pass.
    for build, expected in ((1, "created"), (2, "retrained")):
        assert big.backend.build_vector_index(CHUNKS) == expected
        measured_values[f"build{build}"] = _quality(big, queries, monkeypatch, used)
    with capsys.disabled():
        print("\nquality", json.dumps(measured_values))


def _quality(
    big: Table, queries: list[Any], monkeypatch: pytest.MonkeyPatch, used: list[Route]
) -> dict[str, Any]:
    real_route = vector_index.vector_route
    measured_values: dict[str, Any] = {}
    for name, predicate, token in (
        ("all", EVERYTHING, None),
        ("narrow", acl("narrow"), "narrow"),
        ("tiny", acl("tiny"), "tiny"),
        # Sees nothing: the truth is empty, and so must the answer be.
        ("nobody", acl("nobody"), "nobody"),
    ):
        chunk, document = [], []
        worst = 0.0
        for query in queries:
            # The truth compares every row: on a table with an index only the
            # bypass does (a search without arguments would use the index).
            monkeypatch.setattr(vector_index, "vector_route", lambda h, n: Route.BYPASS)
            truth = list(
                big.backend.search_vector(CHUNKS, predicate, query, limit=303).hits
            )
            monkeypatch.setattr(vector_index, "vector_route", real_route)
            used.clear()
            got = list(
                big.backend.search_vector(CHUNKS, predicate, query, limit=303).hits
            )
            assert used == [Route.INDEX], name
            q = np.asarray(query, dtype=np.float64)
            for hit in got:
                # Distances are those of the stored vectors, for every row.
                stored = big.vectors[(hit.uid, hit.chunk_index)].astype(np.float64)
                exact = 1.0 - float(q @ stored / np.linalg.norm(stored))
                worst = max(worst, abs(exact - hit.distance))
                # No row the user may not see.
                if token is not None:
                    assert token in big.acls[hit.uid], (name, hit.uid)
            chunk.append(_chunk_recall(truth, got))
            document.append(_doc_recall(truth, got))
        assert worst <= 1e-4, (name, worst)
        if name == "nobody":
            assert chunk == document == [None] * len(queries)
            measured_values[name] = {"empty": True}
            continue
        for values in (chunk, document):
            assert -1.0 not in values, name
            measured = [v for v in values if v is not None]
            assert measured, name
            assert sum(measured) / len(measured) >= 0.95, (name, values)
            assert min(measured) >= 0.90, (name, values)
        if name == "tiny":
            assert all(v == 1.0 for v in chunk if v is not None)
        measured_values[name] = {
            "chunk": [None if v is None else round(v, 4) for v in chunk],
            "document": [None if v is None else round(v, 4) for v in document],
            "max_distance_error": worst,
        }
    return measured_values


def test_building_the_vectors_again_removes_the_index(table: Table) -> None:
    # The chunks table is made again with its own indexes only: the search
    # compares every row until the index is made again by hand.
    table.backend.build_vector_index(CHUNKS)
    table.backend.reset_chunks_table(CHUNKS, DIM)
    assert table.backend.vector_index_state(CHUNKS) is None
    table.add(10)
    assert (
        len(
            table.backend.search_vector(CHUNKS, EVERYTHING, table.query(), limit=5).hits
        )
        == 5
    )


def test_a_narrow_range_of_dates_gets_its_rows_on_the_index(table: Table) -> None:
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.backend.predicate import DateRange

    old = datetime(2020, 1, 1, tzinfo=UTC)
    inside = datetime(2026, 11, 23, 10, 0, 30, tzinfo=UTC)
    table.raw.update(values={"effective": old})
    chosen = [f"u{n:06d}" for n in range(3, 1_500, 300)]
    uids = ", ".join(f"'{uid}'" for uid in chosen)
    table.raw.update(where=f"uid IN ({uids})", values={"effective": inside})
    table.backend.refresh(CHUNKS)
    table.backend.build_vector_index(CHUNKS)
    item = DateRange(
        "effective",
        datetime(2026, 11, 23, 10, 0, tzinfo=UTC),
        datetime(2026, 11, 23, 10, 1, tzinfo=UTC),
    )
    predicate = Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME, ranges=(item,))
    for _ in range(3):
        found = table.backend.search_vector(CHUNKS, predicate, table.query(), limit=50)
        # Every row in the range, however few partitions hold them.
        assert {hit.uid for hit in found.hits} == set(chosen)
        assert found.exhausted is True
