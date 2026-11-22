"""A cache made from a copy and imported into a site's directory is used
by the writer's ticks on real LanceDB tables, and the vector search gives
the same order and distances as without a cache."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector import cache_tools
from collective.lancedb.vector.cache import CacheUse
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import new_record
from collective.lancedb.vector.vectorize import TickContext
from collective.lancedb.vector.vectorize import after_apply_changes
from collective.lancedb.vector.vectorize import run_tick

pytestmark = pytest.mark.lancedb

SITE = "/site"
NOW = datetime(2026, 4, 11, tzinfo=UTC)
DIMENSION = 8
SPEC = ModelSpec(
    model_id="fake/bag-of-words",
    dimension=DIMENSION,
    max_tokens=6,
    query_prefix="",
    passage_prefix="",
    pooling="mean",
    hf_repo=None,
    model_file=None,
)


def body(number: int) -> str:
    # Two chunks of four words each, every word its own.
    return " ".join(f"w{number}x{part}" for part in range(8))


def record(number: int) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        f"doc{number:02d}",
        f"{1:016x}",
        "t",
        None,
        body(number),
        FilterColumns(("Anonymous",), None, None),
        body_version=1,
        body_contract=BODY_CONTRACT,
    )


class Model(FakeEmbeddingProvider):
    def __init__(self) -> None:
        super().__init__(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)


class Site:
    def __init__(self, directory: Path, cache: CacheUse | None) -> None:
        self.backend = EmbeddedBackend(directory)
        self.documents = documents_table_name(SITE)
        self.chunks = chunks_table_name(SITE)
        self.backend.ensure_table(self.documents)
        self.state = VectorState(new_record())
        self.model = Model()
        self.cache = cache

    def write(self, *records: DocumentRecord) -> None:
        batch = WriteBatch(
            upserts=records, deletes=(), filter_updates=(), indexed_at=NOW
        )
        result = self.backend.apply(self.documents, batch)
        after_apply_changes(self.state, self.backend, self.chunks, batch, result)

    def run(self) -> None:
        @contextmanager
        def keepalive() -> Any:
            yield type("Keep", (), {"may_continue": lambda self: True})()

        context = TickContext(
            state=self.state,
            site_id=SITE,
            documents=self.documents,
            chunks=self.chunks,
            writes_held=False,
            blocker=None,
            contract=EmbeddingContract(
                SPEC.model_id, DIMENSION, "l2", "chunks-1", "sentence-1"
            ),
            epoch=1,
            provider=self.model,
            cache=self.cache,
        )
        for _ in range(100):
            report = run_tick(
                context,
                self.backend,
                clock=lambda: 0.0,
                lease_ok=lambda: True,
                keepalive=keepalive,
            )
            if not report.progressed and not report.failed:
                return
        raise AssertionError("not settled")

    def embedded(self) -> list[str]:
        return [text for _, texts in self.model.calls for text in texts]

    def nearest(self, query: list[float]) -> list[tuple[str, int, float]]:
        page = self.backend.search_vector(
            self.chunks,
            Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME),
            query,
            limit=50,
        )
        return [(hit.uid, hit.chunk_index, hit.distance) for hit in page.hits]


def test_an_imported_cache_is_used_and_changes_no_result(tmp_path: Path) -> None:
    first = [record(number) for number in range(10)]
    later = [record(number) for number in range(10, 13)]
    # The copy holds every document; a cache is made from it and imported.
    copy = Site(tmp_path / "copy", None)
    copy.write(*first, *later)
    (tmp_path / "out").mkdir()
    cache_tools.run_build(
        ReadOnlyBackend(tmp_path / "copy"),
        EmbeddedBackend(tmp_path / "out"),
        Model(),
        SPEC,
        provider_name="cpu",
    )
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)

    plain = Site(tmp_path / "plain", None)
    cached = Site(tmp_path / "cached", CacheUse(SPEC))
    fingerprint = fingerprint_of(SPEC, cached.model.model_revision)
    assert fingerprint is not None
    report = cache_tools.run_import(cached.backend, file, fingerprint)
    assert report.inserted == 2 * 13
    for site in (plain, cached):
        site.write(*first)
        site.run()
    # Ten documents, two chunks each: the sample of 16 passed.
    assert cached.cache is not None and cached.cache.state == "active"
    for site in (plain, cached):
        site.model.calls.clear()
    for site in (plain, cached):
        site.write(*later)
        site.run()
    assert cached.embedded() == []
    assert len(plain.embedded()) == 6
    model = Model()
    for query in ("w3x0 w3x1", "w11x5 w11x6", "w0x2 w7x3"):
        vector = list(model._vector(query))
        expected = plain.nearest(vector)
        got = cached.nearest(vector)
        assert [hit[:2] for hit in got] == [hit[:2] for hit in expected]
        assert [hit[2] for hit in got] == pytest.approx(
            [hit[2] for hit in expected], abs=1e-4
        )
