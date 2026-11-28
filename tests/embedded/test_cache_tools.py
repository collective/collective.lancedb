"""The explicit steps of the vector cache, on real LanceDB directories:
build from a copy, export, import, drop."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import transaction

from collective.lancedb import config
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.readonly import ReadOnlyBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import CACHE_METADATA_KEY
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.shared import use_backend
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.store import bind_store
from collective.lancedb.vector import cache_tools
from collective.lancedb.vector.cache import compared
from collective.lancedb.vector.cache import decode_fingerprint
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.cache import table_for
from collective.lancedb.vector.cache import text_key
from collective.lancedb.vector.cache_tools import CacheStepRefused
from collective.lancedb.vector.chunker import split

pytestmark = pytest.mark.lancedb

NOW = datetime(2026, 4, 11, tzinfo=UTC)
DIMENSION = 8


def model() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)


def spec() -> ModelSpec:
    return ModelSpec(
        model_id="fake/bag-of-words",
        dimension=DIMENSION,
        max_tokens=6,
        query_prefix="",
        passage_prefix="",
        pooling="mean",
        hf_repo=None,
        model_file=None,
    )


def record(site: str, uid: str, body: str, generation: int = 1) -> DocumentRecord:
    return DocumentRecord(
        site,
        uid,
        f"{generation:016x}",
        "t",
        None,
        body,
        FilterColumns(("Anonymous",), None, None),
        body_version=generation,
        body_contract=BODY_CONTRACT,
    )


def copy_with(directory: Path, site: str, *items: Any) -> Path:
    backend = EmbeddedBackend(directory)
    table = documents_table_name(site)
    backend.ensure_table(table)
    backend.apply(
        table,
        WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=(),
            indexed_at=NOW,
        ),
    )
    backend.close()
    return directory


def texts_of(body: str) -> list[str]:
    chunks, _ = split(body, model())
    return [body[chunk.source_start : chunk.source_end] for chunk in chunks]


def build(
    source: Path, output: Path, **kwargs: Any
) -> tuple[Any, FakeEmbeddingProvider]:
    provider = model()
    output.mkdir(parents=True, exist_ok=True)
    report = cache_tools.run_build(
        ReadOnlyBackend(source),
        EmbeddedBackend(output),
        provider,
        spec(),
        provider_name="cpu",
        **kwargs,
    )
    return report, provider


def rows_of(directory: Path) -> dict[str, list[float]]:
    backend = ReadOnlyBackend(directory)
    (table,) = cache_tools.cache_tables(backend)
    return {
        key: vector
        for batch in backend.cache_batches(table, batch_size=1000)
        for key, vector in batch
    }


BODY_A = "a1 a2 a3 a4 b1 b2 b3 b4 f1 f2 f3 f4"
BODY_B = "b1 b2 b3 b4 d1 d2 d3 d4"


def test_every_row_holds_the_vector_of_its_own_text(tmp_path: Path) -> None:
    source = copy_with(
        tmp_path / "copy",
        "/site",
        record("/site", "a", BODY_A),
        record("/site", "b", BODY_B),
        record("/site", "gone", "g1 g2 g3 g4"),
    )
    copy_with(source, "/site", Tombstone("/site", "gone", f"{2:016x}"))
    report, provider = build(source, tmp_path / "out")
    texts = set(texts_of(BODY_A)) | set(texts_of(BODY_B))
    rows = rows_of(tmp_path / "out")
    # "b1 b2 b3 b4" is in both documents: one row, embedded once.
    assert set(rows) == {text_key(text) for text in texts}
    for text in texts:
        assert rows[text_key(text)] == pytest.approx(provider._vector(text), abs=1e-6)
    embedded = [text for _, batch in provider.calls for text in batch]
    assert sorted(embedded) == sorted(texts)
    assert (report.documents, report.texts, report.repeated, report.embedded) == (
        2,
        5,
        1,
        4,
    )


def test_a_run_again_embeds_only_what_is_new(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    copy_with(source, "/site", record("/site", "b", BODY_B))
    report, provider = build(source, tmp_path / "out")
    embedded = [text for _, batch in provider.calls for text in batch]
    assert embedded == ["d1 d2 d3 d4"]
    # The text both documents have is one text of the batch.
    assert (report.already, report.repeated, report.embedded) == (3, 1, 1)


def test_every_documents_table_is_read_unless_named(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/one", record("/one", "a", "o1 o2 o3 o4"))
    copy_with(source, "/two", record("/two", "b", "t1 t2 t3 t4"))
    report, _ = build(source, tmp_path / "all")
    assert set(rows_of(tmp_path / "all")) == {
        text_key("o1 o2 o3 o4"),
        text_key("t1 t2 t3 t4"),
    }
    assert len(report.tables_read) == 2
    build(source, tmp_path / "one", tables=[documents_table_name("/one")])
    assert set(rows_of(tmp_path / "one")) == {text_key("o1 o2 o3 o4")}


def test_limit_stops_after_that_many_documents(tmp_path: Path) -> None:
    source = copy_with(
        tmp_path / "copy",
        "/site",
        *(record("/site", f"u{n}", f"w{n} x{n} y{n} z{n}") for n in range(5)),
    )
    report, _ = build(source, tmp_path / "out", limit=2)
    assert report.documents == 2
    assert len(rows_of(tmp_path / "out")) == 2


def test_the_copy_is_not_written(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    before = sorted(path.name for path in source.iterdir())
    build(source, tmp_path / "out")
    assert sorted(path.name for path in source.iterdir()) == before


@pytest.mark.parametrize("where", ["same", "inside", "store", "documents"])
def test_an_output_that_is_a_store_is_refused(tmp_path: Path, where: str) -> None:
    from collective.lancedb.store import write_marker

    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    output = {
        "same": source,
        "inside": source / "cache",
        "store": tmp_path / "marked",
        "documents": tmp_path / "other-copy",
    }[where]
    if where == "store":
        write_marker(output, "id-1")
    if where == "documents":
        copy_with(output, "/x", record("/x", "a", "q1 q2 q3 q4"))
    with pytest.raises(CacheStepRefused):
        cache_tools.check_output(source, output)


def test_an_output_made_with_other_libraries_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    monkeypatch.setattr(
        cache_tools,
        "_versions",
        lambda: {"onnxruntime": "9.9", "fastembed": None, "package_version": None},
    )
    with pytest.raises(CacheStepRefused) as caught:
        build(source, tmp_path / "out")
    assert caught.value.reason == "made_differently"


def test_an_unknown_revision_builds_nothing(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    provider = model()
    provider.model_revision = None
    (tmp_path / "out").mkdir()
    with pytest.raises(CacheStepRefused):
        cache_tools.run_build(
            ReadOnlyBackend(source),
            EmbeddedBackend(tmp_path / "out"),
            provider,
            spec(),
            provider_name="cpu",
        )
    assert provider.calls == []


# -- export and import ---------------------------------------------------------


def current() -> dict[str, Any]:
    fingerprint = fingerprint_of(spec(), "fake-revision-1")
    assert fingerprint is not None
    return fingerprint


def test_export_then_import_keeps_rows_and_fingerprint(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    exported = cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    stored = decode_fingerprint(pq.read_schema(str(file)).metadata[CACHE_METADATA_KEY])
    assert stored is not None and stored["provider"] == "cpu"
    site = EmbeddedBackend(tmp_path / "site")
    (tmp_path / "site").mkdir()
    report = cache_tools.run_import(site, file, current())
    assert (report.inserted, report.refused_rows, report.stopped) == (3, 0, False)
    assert rows_of(tmp_path / "site") == rows_of(tmp_path / "out")
    assert exported.rows == 3
    again = cache_tools.run_import(site, file, current())
    assert (again.inserted, again.present) == (0, 3)


def test_a_file_of_another_model_is_refused(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    (tmp_path / "site").mkdir()
    for name, value in [("revision", "other"), ("passage_prefix", "passage: ")]:
        with pytest.raises(CacheStepRefused) as caught:
            cache_tools.run_import(
                EmbeddedBackend(tmp_path / "site"),
                file,
                dict(current(), **{name: value}),
            )
        assert caught.value.reason == "fingerprint_mismatch"


def test_rows_that_are_not_vectors_are_refused_and_counted(tmp_path: Path) -> None:
    fingerprint = dict(current(), provider="cpu")
    raw = json.dumps(fingerprint, sort_keys=True).encode()
    schema = pa.schema(
        [
            pa.field("text_sha256", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), DIMENSION)),
        ],
        metadata={CACHE_METADATA_KEY: raw},
    )
    good = [1.0] + [0.0] * (DIMENSION - 1)
    keys = [text_key("ok"), text_key("zero"), text_key("nan"), "NOT-A-KEY"]
    vectors = [good, [0.0] * DIMENSION, [float("nan")] + [0.0] * 7, good]
    file = tmp_path / "bad.parquet"
    pq.write_table(
        pa.Table.from_arrays(
            [
                pa.array(keys),
                pa.FixedSizeListArray.from_arrays(
                    pa.array([v for vector in vectors for v in vector], pa.float32()),
                    DIMENSION,
                ),
            ],
            schema=schema,
        ),
        str(file),
    )
    (tmp_path / "site").mkdir()
    report = cache_tools.run_import(EmbeddedBackend(tmp_path / "site"), file, current())
    assert (report.inserted, report.refused_rows) == (1, 3)
    assert (report.rows_left, report.next_step) == (0, "")
    assert set(rows_of(tmp_path / "site")) == {text_key("ok")}


def test_refused_rows_count_as_read_when_an_import_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_rows_that_are_not_vectors_are_refused_and_counted(tmp_path)
    (tmp_path / "other").mkdir()
    monkeypatch.setattr(cache_tools, "ROWS_PER_READ", 2)
    # The first read holds a good row and a refused one; then it stops.
    answers = iter([True, True, False])
    report = cache_tools.run_import(
        EmbeddedBackend(tmp_path / "other"),
        tmp_path / "bad.parquet",
        current(),
        may_continue=lambda: next(answers, False),
    )
    assert (report.inserted, report.refused_rows) == (1, 1)
    assert (report.rows_in_file, report.rows_left) == (4, 2)


def test_an_import_that_loses_the_lease_stops(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    report = cache_tools.run_import(site, file, current(), may_continue=lambda: False)
    # Stopped before the first change: no table was made.
    assert report.stopped is True
    assert report.maintenance == "not run"
    assert site.list_tables() == []
    assert (report.rows_in_file, report.rows_left) == (3, 3)
    assert report.next_step == cache_tools.RUN_AGAIN


def test_a_stopped_import_says_what_is_left_and_goes_on_when_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    monkeypatch.setattr(cache_tools, "ROWS_PER_READ", 1)
    # The table is made and one row read; the lease is lost before the next.
    answers = iter([True, True, False])
    report = cache_tools.run_import(
        site, file, current(), may_continue=lambda: next(answers, False)
    )
    assert report.stopped is True
    assert (report.inserted, report.rows_in_file, report.rows_left) == (1, 3, 2)
    assert report.next_step == cache_tools.RUN_AGAIN
    again = cache_tools.run_import(site, file, current())
    assert (again.inserted, again.present) == (2, 1)
    assert again.stopped is False
    assert (again.rows_left, again.next_step) == (0, "")


def test_an_import_to_the_end_has_nothing_left(tmp_path: Path) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    (tmp_path / "site").mkdir()
    report = cache_tools.run_import(EmbeddedBackend(tmp_path / "site"), file, current())
    assert report.stopped is False
    assert (report.rows_in_file, report.rows_left, report.next_step) == (3, 0, "")


# -- the production checks -----------------------------------------------------


class App:
    def __init__(self, db: Any) -> None:
        self._manager = transaction.TransactionManager()
        self._p_jar = db.open(transaction_manager=self._manager)


@pytest.fixture
def production(file_db: Any, tmp_path: Path) -> Any:
    """A bound directory and a ZODB, as a site's process sees them."""
    directory = tmp_path / "lancedb"
    settings = config.Settings(
        role=config.Role.WRITER, uri=directory, client_home=tmp_path
    )
    lease.acquire(file_db, "first-writer", now=0.0, ttl=60)
    assert bind_store(file_db, settings, mode="auto", owner="first-writer")
    lease.release(file_db, "first-writer")
    with config.use_settings(settings), use_backend(EmbeddedBackend(directory)):
        yield App(file_db), directory, settings


def exported_file(tmp_path: Path) -> Path:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    return file


@pytest.fixture
def site_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_tools, "_site_fingerprint", lambda model_id: current())


@pytest.mark.usefixtures("site_model")
def test_import_and_drop_in_the_site_process(production: Any, tmp_path: Path) -> None:
    app, directory, _ = production
    report = cache_tools.import_file(app, exported_file(tmp_path))
    assert report.inserted == 3
    # The lease was given back.
    assert lease.read(app._p_jar.db()) is None
    table = table_for(current())
    assert cache_tools.drop(app) == table
    assert not EmbeddedBackend(directory).table_exists(table)


@pytest.mark.usefixtures("site_model")
@pytest.mark.parametrize("role", ["reader", "none"])
def test_only_a_writer_process_changes_the_cache(
    production: Any, tmp_path: Path, role: str
) -> None:
    app, _, settings = production
    with config.use_settings(replace(settings, role=config.Role(role))):
        with pytest.raises(CacheStepRefused) as caught:
            cache_tools.import_file(app, exported_file(tmp_path))
        assert caught.value.reason == "role_not_writer"
        with pytest.raises(CacheStepRefused):
            cache_tools.drop(app)


@pytest.mark.usefixtures("site_model")
def test_a_running_writer_keeps_the_cache_unchanged(
    production: Any, tmp_path: Path
) -> None:
    import time

    app, _, _ = production
    lease.acquire(app._p_jar.db(), "the-writer", now=time.time(), ttl=60)
    with pytest.raises(CacheStepRefused) as caught:
        cache_tools.import_file(app, exported_file(tmp_path))
    assert caught.value.reason == "writer_running"


@pytest.mark.usefixtures("site_model")
def test_a_directory_that_is_not_the_site_s_is_not_written(
    file_db: Any, tmp_path: Path
) -> None:
    # Nothing bound: an empty directory would become a directory with
    # tables only, which the site's writer would then refuse.
    directory = tmp_path / "empty"
    settings = config.Settings(
        role=config.Role.WRITER, uri=directory, client_home=tmp_path
    )
    file = exported_file(tmp_path)
    with (
        config.use_settings(settings),
        use_backend(EmbeddedBackend(directory)),
        pytest.raises(CacheStepRefused) as caught,
    ):
        cache_tools.import_file(App(file_db), file)
    assert caught.value.reason == "store_unbound_empty"
    assert not directory.exists() or not any(directory.iterdir())


# -- the command line ----------------------------------------------------------


def test_the_command_line_checks_its_arguments(tmp_path: Path) -> None:
    out = io.StringIO()
    assert cache_tools.main([], out=out) == 2
    assert (
        cache_tools.main(
            ["build", str(tmp_path / "missing"), str(tmp_path / "o")],
            environ={},
            out=out,
        )
        == 2
    )
    copy = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    assert (
        cache_tools.main(["build", str(copy), str(tmp_path / "o")], environ={}, out=out)
        == 2
    )
    assert "FASTEMBED_CACHE_PATH" in out.getvalue()
    assert (
        cache_tools.main(
            ["build", str(copy), str(copy)],
            environ={"FASTEMBED_CACHE_PATH": "x"},
            out=out,
        )
        == 2
    )


def test_build_reads_no_site_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.embedding import provider as provider_module

    copy = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    production = tmp_path / "production"
    production.mkdir()

    class Loaded(FakeEmbeddingProvider):
        def __init__(
            self, spec: Any, *, threads: int, allow_download: bool, gpu: bool = False
        ) -> None:
            assert allow_download is False
            assert gpu is False
            super().__init__(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)

    monkeypatch.setattr(provider_module, "FastEmbedProvider", Loaded)
    monkeypatch.setattr(provider_module, "fastembed_available", lambda: True)
    monkeypatch.setattr(provider_module, "resolve_spec", lambda model_id: spec())
    out = io.StringIO()
    environ = {
        "FASTEMBED_CACHE_PATH": str(tmp_path / "models"),
        "COLLECTIVE_LANCEDB_EMBEDDING_THREADS": "1",
        "COLLECTIVE_LANCEDB_URI": str(production),
        "COLLECTIVE_LANCEDB_ROLE": "none",
    }
    assert (
        cache_tools.main(
            ["build", str(copy), str(tmp_path / "out")], environ=environ, out=out
        )
        == 0
    ), out.getvalue()
    assert list(production.iterdir()) == []
    assert "embedded: 3" in out.getvalue()
    assert compared(current()) == compared(
        decode_fingerprint(
            ReadOnlyBackend(tmp_path / "out").cache_metadata(table_for(current()))
        )
        or {}
    )


def test_a_file_of_another_width_is_refused_before_a_table_is_made(
    tmp_path: Path,
) -> None:
    raw = json.dumps(dict(current(), provider="cpu"), sort_keys=True).encode()
    schema = pa.schema(
        [
            pa.field("text_sha256", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), DIMENSION + 1)),
        ],
        metadata={CACHE_METADATA_KEY: raw},
    )
    file = tmp_path / "wide.parquet"
    pq.write_table(
        pa.Table.from_arrays(
            [
                pa.array([text_key("a")]),
                pa.FixedSizeListArray.from_arrays(
                    pa.array([1.0] * (DIMENSION + 1), pa.float32()), DIMENSION + 1
                ),
            ],
            schema=schema,
        ),
        str(file),
    )
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    with pytest.raises(CacheStepRefused) as caught:
        cache_tools.run_import(site, file, current())
    assert caught.value.reason == "unreadable"
    assert site.list_tables() == []


def test_an_import_maintains_its_table_on_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = copy_with(
        tmp_path / "copy",
        "/site",
        *(record("/site", f"u{n}", f"w{n} x{n} y{n} z{n}") for n in range(5)),
    )
    build(source, tmp_path / "out")
    file = tmp_path / "cache.parquet"
    cache_tools.run_export(ReadOnlyBackend(tmp_path / "out"), file)
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    runs: list[Any] = []
    real = site.maintain

    def counted(table: Any, policy: Any, **kwargs: Any) -> Any:
        runs.append(policy.retention_seconds)
        return real(table, policy, **kwargs)

    monkeypatch.setattr(site, "maintain", counted)
    monkeypatch.setattr(cache_tools, "ROWS_PER_READ", 1)
    monkeypatch.setattr(cache_tools, "ROWS_BETWEEN_MAINTENANCE", 2)
    report = cache_tools.run_import(site, file, current())
    assert report.inserted == 5
    # Twice on the way (after 2 and 4 rows) and once at the end, never with
    # a retention of zero.
    assert len(runs) == 3
    assert all(seconds > 0 for seconds in runs)


@pytest.mark.usefixtures("site_model")
def test_drop_needs_the_lease_too(production: Any) -> None:
    import time

    app, _, _ = production
    lease.acquire(app._p_jar.db(), "the-writer", now=time.time(), ttl=60)
    with pytest.raises(CacheStepRefused) as caught:
        cache_tools.drop(app)
    assert caught.value.reason == "writer_running"


def test_the_model_is_loaded_before_the_lease_is_taken(
    production: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _ = production
    held: list[Any] = []

    def loading(model_id: str) -> dict[str, Any]:
        held.append(lease.read(app._p_jar.db()))
        return current()

    monkeypatch.setattr(cache_tools, "_site_fingerprint", loading)
    cache_tools.import_file(app, exported_file(tmp_path))
    assert held == [None]
    assert lease.read(app._p_jar.db()) is None


def test_a_build_that_could_cut_no_document_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.embedding import provider as provider_module

    copy = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))

    class Broken(FakeEmbeddingProvider):
        def __init__(
            self, spec: Any, *, threads: int, allow_download: bool, gpu: bool = False
        ) -> None:
            super().__init__(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)

        def offsets(self, text: str) -> list[tuple[int, int]]:
            raise RuntimeError("the tokenizer is broken")

    monkeypatch.setattr(provider_module, "FastEmbedProvider", Broken)
    monkeypatch.setattr(provider_module, "fastembed_available", lambda: True)
    monkeypatch.setattr(provider_module, "resolve_spec", lambda model_id: spec())
    out = io.StringIO()
    environ = {"FASTEMBED_CACHE_PATH": "x", "COLLECTIVE_LANCEDB_EMBEDDING_THREADS": "1"}
    args = ["build", str(copy), str(tmp_path / "out")]
    assert cache_tools.main(args, environ=environ, out=out) == 1
    assert "unreadable_documents: 1" in out.getvalue()


def test_an_import_whose_lease_ends_during_maintenance_says_so(tmp_path: Path) -> None:
    file = exported_file(tmp_path)
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    calls = iter([True, True, True, False])
    report = cache_tools.run_import(
        site, file, current(), may_continue=lambda: next(calls, False)
    )
    assert report.inserted == 3
    assert report.maintenance == "interrupted"


def test_a_failed_maintenance_is_not_reported_as_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.records import MaintenanceReport
    from collective.lancedb.backend.records import StepResult

    file = exported_file(tmp_path)
    (tmp_path / "site").mkdir()
    site = EmbeddedBackend(tmp_path / "site")
    failed = MaintenanceReport(
        table="t",
        version_before=1,
        version_after=1,
        unindexed_before=3,
        unindexed_after=3,
        versions_removed=0,
        steps=(StepResult("index", True, False, 0.0, "OSError"),),
    )
    monkeypatch.setattr(site, "maintain", lambda *args, **kwargs: failed)
    report = cache_tools.run_import(site, file, current())
    assert report.inserted == 3
    assert report.maintenance == "failed: index OSError"
    ok = cache_tools.run_import(EmbeddedBackend(tmp_path / "site"), file, current())
    assert ok.maintenance == "done"


def test_a_build_whose_maintenance_failed_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cache_tools, "maintenance_outcome", lambda report: "interrupted"
    )
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    report, _ = build(source, tmp_path / "out")
    assert report.embedded == 3
    assert report.maintenance == "interrupted"


@pytest.mark.usefixtures("site_model")
def test_a_lost_lease_changes_nothing(
    production: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, directory, _ = production
    monkeypatch.setattr(cache_tools._Writing, "holds", lambda self: False)
    report = cache_tools.import_file(app, exported_file(tmp_path))
    assert report.stopped is True
    assert not EmbeddedBackend(directory).table_exists(table_for(current()))
    with pytest.raises(CacheStepRefused) as caught:
        cache_tools.drop(app)
    assert caught.value.reason == "writer_running"
    assert lease.read(app._p_jar.db()) is None


def test_null_elements_are_refused_rows(tmp_path: Path) -> None:
    raw = json.dumps(dict(current(), provider="cpu"), sort_keys=True).encode()
    schema = pa.schema(
        [
            pa.field("text_sha256", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), DIMENSION)),
        ],
        metadata={CACHE_METADATA_KEY: raw},
    )
    good = [1.0] + [0.0] * (DIMENSION - 1)
    holed = [1.0, None] + [0.0] * (DIMENSION - 2)
    file = tmp_path / "holes.parquet"
    pq.write_table(
        pa.Table.from_arrays(
            [
                pa.array([text_key("ok"), text_key("holed")]),
                pa.FixedSizeListArray.from_arrays(
                    pa.array(good + holed, pa.float32()), DIMENSION
                ),
            ],
            schema=schema,
        ),
        str(file),
    )
    (tmp_path / "site").mkdir()
    report = cache_tools.run_import(EmbeddedBackend(tmp_path / "site"), file, current())
    assert (report.inserted, report.refused_rows) == (1, 1)
    assert set(rows_of(tmp_path / "site")) == {text_key("ok")}


def _foreign_cache_table(
    directory: Path, *, width: int, metadata: bytes | None
) -> None:
    """A table with the cache table's name for ``current()``, made past the
    backend: another width of vectors, or no fingerprint."""
    import lancedb

    fields = [
        pa.field("text_sha256", pa.string(), nullable=False),
        pa.field("vector", pa.list_(pa.float32(), width), nullable=False),
    ]
    schema = pa.schema(
        fields, metadata=None if metadata is None else {CACHE_METADATA_KEY: metadata}
    )
    directory.mkdir(parents=True, exist_ok=True)
    lancedb.connect(str(directory)).create_table(table_for(current()), schema=schema)


def test_a_build_output_with_vectors_of_another_width_is_refused(
    tmp_path: Path,
) -> None:
    source = copy_with(tmp_path / "copy", "/site", record("/site", "a", BODY_A))
    raw = json.dumps(dict(current(), provider="cpu"), sort_keys=True).encode()
    _foreign_cache_table(tmp_path / "out", width=DIMENSION + 1, metadata=raw)
    with pytest.raises(CacheStepRefused) as caught:
        build(source, tmp_path / "out")
    assert caught.value.reason == "unreadable"


def test_an_import_into_a_table_without_a_fingerprint_is_refused(
    tmp_path: Path,
) -> None:
    file = exported_file(tmp_path)
    _foreign_cache_table(tmp_path / "site", width=DIMENSION, metadata=None)
    with pytest.raises(CacheStepRefused) as caught:
        cache_tools.run_import(EmbeddedBackend(tmp_path / "site"), file, current())
    assert caught.value.reason == "unreadable"
