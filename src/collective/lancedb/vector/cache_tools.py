"""The explicit steps that put vectors into a cache table, or take them out.

    python -m collective.lancedb.vector.cache build SOURCE OUTPUT
        [--table NAME]... [--model ID] [--limit DOCUMENTS] [--provider cpu|cuda]
    python -m collective.lancedb.vector.cache export DIRECTORY FILE [--table NAME]

``build`` reads the documents tables of a copy of a LanceDB directory,
cuts their bodies into chunks as the writer does and embeds the texts the
cache table of OUTPUT does not have yet. It needs no Plone site and no
ZODB, and it reads neither ``COLLECTIVE_LANCEDB_URI`` nor
``COLLECTIVE_LANCEDB_ROLE``: the directories are the arguments. The copy
is opened read-only; OUTPUT must be a new directory or one that holds
cache tables only. ``FASTEMBED_CACHE_PATH`` must name the model directory
the production site uses, so that the revision is the same.

``--provider cuda`` embeds on the GPU. This is the only place that may:
a Plone process always embeds on the CPU. The model must get the GPU, or
the build stops, since ONNX Runtime would fall back to the CPU with no
more than a warning.

``export`` writes a cache table to a parquet file, with its fingerprint.

``import_file`` and ``drop`` change the cache table of a production
directory. They run in the site's own process (``zconsole run`` or
``zconsole debug``) with the role ``writer``, check the directory against
the ZODB like the worker does, and take the writer lease: stop the writer
first.

Exit status of the command line: 0 when it worked, 1 when it could not be
done, 2 when the call or the environment is wrong.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from importlib import metadata
from pathlib import Path
from typing import Any
from typing import TextIO

from collective.lancedb.backend.cache import is_cache_key
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import RETENTION_DEFAULT_SECONDS
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.schema import CACHE_METADATA_KEY
from collective.lancedb.backend.schema import CHUNKS_TABLE_PREFIX
from collective.lancedb.backend.schema import TABLE_PREFIX
from collective.lancedb.backend.schema import is_cache_table_name
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.provider import EmbeddingDimensionMismatch
from collective.lancedb.embedding.provider import EmbeddingNotNormalizable
from collective.lancedb.embedding.provider import finish_vector
from collective.lancedb.vector.cache import RECORD_ONLY
from collective.lancedb.vector.cache import cache_vector
from collective.lancedb.vector.cache import compared
from collective.lancedb.vector.cache import decode_fingerprint
from collective.lancedb.vector.cache import encode_fingerprint
from collective.lancedb.vector.cache import fingerprint_hash
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.cache import forget_cache_uses
from collective.lancedb.vector.cache import table_for
from collective.lancedb.vector.cache import table_mismatch
from collective.lancedb.vector.cache import text_key
from collective.lancedb.vector.chunker import split

logger = logging.getLogger(__name__)

#: Documents read from a copy in one go.
DOCUMENTS_PER_READ = 200
#: Texts collected before the output table is asked which it has.
TEXTS_PER_BATCH = 512
#: Rows written to the output table between two runs of its maintenance,
#: so that asking for keys does not slow down on rows outside the index.
ROWS_BETWEEN_MAINTENANCE = 100_000
#: Rows read from a file or a table at a time.
ROWS_PER_READ = 10_000

#: Reasons a step refuses to run.
ROLE_NOT_WRITER = "role_not_writer"
WRITER_RUNNING = "writer_running"

_BAD_VECTOR = (EmbeddingDimensionMismatch, EmbeddingNotNormalizable)


class CacheStepRefused(RuntimeError):
    """A step did not run; ``reason`` says why (a fixed word)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _versions() -> dict[str, str | None]:
    found: dict[str, str | None] = {"onnxruntime": _runtime_version()}
    for name, distribution in (
        ("fastembed", "fastembed"),
        ("package_version", "collective.lancedb"),
    ):
        try:
            found[name] = metadata.version(distribution)
        except metadata.PackageNotFoundError:
            found[name] = None
    return found


def _runtime_version() -> str | None:
    from collective.lancedb.embedding.provider import runtime_version

    return runtime_version()


def made_here(
    spec: ModelSpec, revision: str | None, provider_name: str
) -> dict[str, Any]:
    """The fingerprint of vectors made in this process, with what is only
    recorded (the provider, the library versions)."""
    fingerprint = fingerprint_of(spec, revision)
    if fingerprint is None:
        raise CacheStepRefused(
            "revision_unknown", "the revision of the loaded model is not known"
        )
    return {**fingerprint, "provider": provider_name, **_versions()}


def _recorded(fingerprint: Mapping[str, Any]) -> dict[str, Any]:
    return {name: fingerprint.get(name) for name in RECORD_ONLY if name != "rows"}


# -- build ------------------------------------------------------------------------


@dataclass
class BuildReport:
    documents: int = 0
    unreadable_documents: int = 0
    texts: int = 0
    already: int = 0
    repeated: int = 0
    embedded: int = 0
    fingerprint: str = ""
    provider: str = ""
    table: str = ""
    seconds: float = 0.0
    tables_read: list[str] = field(default_factory=list)
    #: The outcome of the last maintenance of the output table.
    maintenance: str = ""


def _within(inner: Path, outer: Path) -> bool:
    try:
        inner.relative_to(outer)
    except ValueError:
        return False
    return True


def check_output(source: Path, output: Path) -> None:
    """Refuse an output directory that is the copy, inside it, or that
    holds anything but cache tables (a store: a site's directory or a copy
    of one)."""
    from collective.lancedb.store import MARKER_NAME

    source, output = source.resolve(), output.resolve()
    if output == source or _within(output, source):
        raise CacheStepRefused("output_in_source", "write the cache elsewhere")
    if not output.exists():
        return
    if (output / MARKER_NAME).exists():
        raise CacheStepRefused("output_is_a_store", "the output holds a site's store")
    for entry in output.iterdir():
        if entry.name.startswith((TABLE_PREFIX, CHUNKS_TABLE_PREFIX)):
            raise CacheStepRefused(
                "output_is_a_store", "the output holds documents or chunks tables"
            )


def documents_tables(source: LanceBackend, named: Sequence[str]) -> list[TableName]:
    """The documents tables to read: the named ones, or every one."""
    present = source.list_tables()
    if named:
        missing = sorted(set(named) - set(present))
        if missing:
            raise CacheStepRefused("table_missing", ", ".join(missing))
        return [TableName(name) for name in named]
    return [name for name in present if name.startswith(TABLE_PREFIX)]


def _documents(
    source: LanceBackend, table: TableName, limit: int | None, report: BuildReport
) -> Iterator[Any]:
    site_id = source.first_site_id(table)
    if site_id is None:
        return
    after: str | None = None
    while True:
        records = source.read_records(
            table, site_id, after_uid=after, limit=DOCUMENTS_PER_READ
        )
        if not records:
            return
        for record in records:
            if limit is not None and report.documents >= limit:
                return
            report.documents += 1
            yield record
        after = records[-1].uid


def _open_output(output: LanceBackend, fingerprint: dict[str, Any]) -> TableName:
    """The output's table for ``fingerprint``. A table made by another set
    of libraries is refused: its rows would be a mix nobody can tell
    apart afterwards. Make the cache in a new directory then."""
    table = table_for(fingerprint)
    if output.table_exists(table):
        mismatch = table_mismatch(output, table, fingerprint)
        if mismatch is not None:
            raise CacheStepRefused(mismatch, "the output table differs")
        stored = decode_fingerprint(output.cache_metadata(table)) or {}
        if _recorded(stored) != _recorded(fingerprint):
            raise CacheStepRefused(
                "made_differently",
                "the output table was made with other library versions or "
                "another provider; build into a new directory",
            )
        return table
    output.ensure_cache_table(
        table, int(fingerprint["dimension"]), encode_fingerprint(fingerprint)
    )
    return table


def run_build(
    source: LanceBackend,
    output: LanceBackend,
    provider: Any,
    spec: ModelSpec,
    *,
    provider_name: str,
    tables: Sequence[str] = (),
    limit: int | None = None,
    clock: Any = time.monotonic,
) -> BuildReport:
    """Embed the texts of the copy that the output table does not have."""
    started = clock()
    fingerprint = made_here(spec, provider.revision(), provider_name)
    report = BuildReport(
        fingerprint=fingerprint_hash(fingerprint), provider=provider_name
    )
    chosen = documents_tables(source, tables)
    table = _open_output(output, fingerprint)
    report.table = table
    pending: list[str] = []
    since_maintenance = 0

    def flush() -> None:
        nonlocal since_maintenance
        if not pending:
            return
        order: list[str] = []
        texts: dict[str, str] = {}
        for text in pending:
            key = text_key(text)
            if key in texts:
                report.repeated += 1
                continue
            texts[key] = text
            order.append(key)
        pending.clear()
        found = output.lookup_cache(table, order)
        report.already += len(found)
        wanted = [key for key in order if key not in found]
        if not wanted:
            return
        vectors = provider.embed_passages([texts[key] for key in wanted])
        rows = [
            (key, finish_vector(vector, dimension=spec.dimension))
            for key, vector in zip(wanted, vectors, strict=True)
        ]
        written = output.add_cache_rows(table, rows)
        report.embedded += written.inserted
        since_maintenance += written.inserted
        if since_maintenance >= ROWS_BETWEEN_MAINTENANCE:
            report.maintenance = _maintain_output(output, table)
            since_maintenance = 0

    for name in chosen:
        report.tables_read.append(name)
        for record in _documents(source, name, limit, report):
            try:
                chunks, _truncated = split(record.body, provider)
            except Exception:
                report.unreadable_documents += 1
                continue
            for chunk in chunks:
                pending.append(record.body[chunk.source_start : chunk.source_end])
                report.texts += 1
            if len(pending) >= TEXTS_PER_BATCH:
                flush()
        if limit is not None and report.documents >= limit:
            break
    flush()
    report.maintenance = _maintain_output(output, table)
    report.seconds = round(clock() - started, 1)
    return report


def _maintain_output(output: LanceBackend, table: TableName) -> str:
    # Nobody reads the output of a build while it runs: old versions can go
    # at once.
    return maintenance_outcome(
        output.maintain(
            table, MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
        )
    )


def maintenance_outcome(report: Any) -> str:
    """``done``, ``interrupted``, or ``failed: <step> <error>``: the rows
    of a step are in either way, but an index or a cleanup that did not
    run is not reported as done."""
    failed = [f"{step.name} {step.error}" for step in report.steps if step.error]
    if failed:
        return "failed: " + ", ".join(failed)
    if report.interrupted:
        return "interrupted"
    return "done"


def build(
    argv_options: argparse.Namespace, environ: Mapping[str, str], out: TextIO
) -> int:
    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.readonly import ReadOnlyBackend
    from collective.lancedb.config import ConfigurationError
    from collective.lancedb.embedding.download import CACHE_ENV
    from collective.lancedb.embedding.models import UnknownModel
    from collective.lancedb.embedding.provider import EmbeddingUnavailable
    from collective.lancedb.embedding.provider import FastEmbedProvider
    from collective.lancedb.embedding.provider import embedding_threads
    from collective.lancedb.embedding.provider import fastembed_available
    from collective.lancedb.embedding.provider import resolve_spec

    source_path = Path(argv_options.source)
    output_path = Path(argv_options.output)
    if not source_path.is_dir():
        print(f"not a directory: {source_path}", file=out)
        return 2
    if not environ.get(CACHE_ENV, "").strip():
        print(f"{CACHE_ENV} is not set: name the model directory of the site", file=out)
        return 2
    try:
        check_output(source_path, output_path)
        spec = resolve_spec(argv_options.model)
        threads = embedding_threads(environ)
    except CacheStepRefused as exc:
        print(f"refused: {exc}", file=out)
        return 2
    except (UnknownModel, ConfigurationError) as exc:
        print(str(exc), file=out)
        return 2
    if threads is None:
        print("COLLECTIVE_LANCEDB_EMBEDDING_THREADS is not set", file=out)
        return 2
    if not fastembed_available():
        print(
            "the embedding library is not installed: install "
            "collective.lancedb[vector]",
            file=out,
        )
        return 1
    gpu = argv_options.provider == "cuda"
    provider = FastEmbedProvider(spec, threads=threads, allow_download=False, gpu=gpu)
    try:
        provider.preload()
    except EmbeddingUnavailable as exc:
        print(f"cannot load {spec.model_id}: {exc.detail or exc.reason}", file=out)
        return 1
    if not provider.revision():
        print("refused: the revision of the loaded model is not known", file=out)
        return 1
    output_path.mkdir(parents=True, exist_ok=True)
    try:
        report = run_build(
            ReadOnlyBackend(source_path),
            EmbeddedBackend(output_path),
            provider,
            spec,
            provider_name=argv_options.provider,
            tables=argv_options.table or (),
            limit=argv_options.limit,
        )
    except CacheStepRefused as exc:
        print(f"refused: {exc}", file=out)
        return 1
    except Exception as exc:
        # A table that cannot be read ends the run: a partial cache is not
        # reported as a finished one.
        print(f"failed: {type(exc).__name__}: {exc}", file=out)
        return 1
    _print_report(report, out)
    if report.documents and report.unreadable_documents == report.documents:
        print("failed: no document could be cut into chunks", file=out)
        return 1
    if report.maintenance != "done":
        # The rows are in; run the build again to finish the table.
        print(f"failed: maintenance {report.maintenance}", file=out)
        return 1
    return 0


def _print_report(report: Any, out: TextIO) -> None:
    for name, value in vars(report).items():
        print(f"{name}: {value}", file=out)


# -- export -----------------------------------------------------------------------


@dataclass
class ExportReport:
    table: str
    rows: int
    fingerprint: str


def cache_tables(backend: LanceBackend) -> list[TableName]:
    return [name for name in backend.list_tables() if is_cache_table_name(name)]


def run_export(
    backend: LanceBackend, path: Path, table: str | None = None
) -> ExportReport:
    """Write a cache table to a parquet file, with its stored fingerprint."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    tables = cache_tables(backend)
    if table is None:
        if len(tables) != 1:
            raise CacheStepRefused(
                "table_not_chosen", f"{len(tables)} cache tables; name one with --table"
            )
        chosen = tables[0]
    elif table in tables:
        chosen = TableName(table)
    else:
        raise CacheStepRefused("table_missing", table)
    raw = backend.cache_metadata(chosen)
    fingerprint = decode_fingerprint(raw)
    if raw is None or fingerprint is None:
        raise CacheStepRefused("unreadable", "the table has no fingerprint")
    dimension = int(fingerprint["dimension"])
    schema = pa.schema(
        [
            pa.field("text_sha256", pa.string(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), dimension), nullable=False),
        ],
        metadata={CACHE_METADATA_KEY: raw},
    )
    partial = path.with_name(path.name + ".partial")
    rows = 0
    with pq.ParquetWriter(str(partial), schema) as writer:
        for batch in backend.cache_batches(chosen, batch_size=ROWS_PER_READ):
            if not batch:
                continue
            writer.write_table(
                pa.Table.from_arrays(
                    [
                        pa.array([key for key, _ in batch], pa.string()),
                        pa.FixedSizeListArray.from_arrays(
                            pa.array(
                                [value for _, vector in batch for value in vector],
                                pa.float32(),
                            ),
                            dimension,
                        ),
                    ],
                    schema=schema,
                )
            )
            rows += len(batch)
    os.replace(partial, path)
    return ExportReport(
        table=chosen, rows=rows, fingerprint=fingerprint_hash(fingerprint)
    )


def export(options: argparse.Namespace, out: TextIO) -> int:
    from collective.lancedb.backend.readonly import ReadOnlyBackend

    directory = Path(options.directory)
    if not directory.is_dir():
        print(f"not a directory: {directory}", file=out)
        return 2
    try:
        report = run_export(
            ReadOnlyBackend(directory), Path(options.file), options.table
        )
    except CacheStepRefused as exc:
        print(f"refused: {exc}", file=out)
        return 1
    _print_report(report, out)
    return 0


# -- the production steps (in the site's process) ------------------------------------


@dataclass
class ImportReport:
    table: str = ""
    inserted: int = 0
    present: int = 0
    repeated: int = 0
    refused_rows: int = 0
    fingerprint: str = ""
    stopped: bool = False
    #: Rows of the file, read or not.
    rows_in_file: int = 0
    #: Rows of the file not read yet: above zero only when it stopped.
    rows_left: int = 0
    #: What to do next; empty when the import went to the end.
    next_step: str = ""
    #: ``done``, ``interrupted``, ``failed: ...``, or ``not run`` (the
    #: import stopped first). Run the same file again to finish.
    maintenance: str = "not run"
    seconds: float = 0.0


def file_fingerprint(path: Path) -> tuple[bytes, dict[str, Any]]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pq.read_schema(str(path))
    raw = (schema.metadata or {}).get(CACHE_METADATA_KEY)
    fingerprint = decode_fingerprint(raw)
    if raw is None or fingerprint is None:
        raise CacheStepRefused("unreadable", "the file has no fingerprint")
    names = schema.names
    if names[:2] != ["text_sha256", "vector"]:
        raise CacheStepRefused("unreadable", "the file has other columns")
    vector = schema.field("vector").type
    dimension = fingerprint.get("dimension")
    if (
        not pa.types.is_fixed_size_list(vector)
        or vector.list_size != dimension
        or not pa.types.is_float32(vector.value_type)
    ):
        raise CacheStepRefused(
            "unreadable", "the vectors of the file do not have the fingerprint's width"
        )
    return bytes(raw), fingerprint


def file_rows(path: Path) -> Iterator[list[tuple[Any, Any]]]:
    import pyarrow.parquet as pq

    handle = pq.ParquetFile(str(path))
    for batch in handle.iter_batches(
        batch_size=ROWS_PER_READ, columns=["text_sha256", "vector"]
    ):
        keys = batch.column("text_sha256").to_pylist()
        vectors = batch.column("vector").to_pylist()
        yield list(zip(keys, vectors, strict=True))


def checked_rows(
    rows: Sequence[tuple[Any, Any]], dimension: int
) -> tuple[list[tuple[str, list[float]]], int]:
    """The rows that are a cache key and a vector the provider accepts, and
    how many were refused."""
    kept: list[tuple[str, list[float]]] = []
    refused = 0
    for key, vector in rows:
        if not is_cache_key(key):
            refused += 1
            continue
        checked = cache_vector(vector, dimension)
        if checked is None:
            refused += 1
            continue
        kept.append((key, checked))
    return kept, refused


def run_import(
    backend: LanceBackend,
    path: Path,
    current: Mapping[str, Any],
    *,
    may_continue: Any = lambda: True,
    clock: Any = time.monotonic,
) -> ImportReport:
    """Put the rows of a file into this directory's cache table, when the
    file's vectors are those the site's model makes (``current``)."""
    started = clock()
    raw, fingerprint = file_fingerprint(path)
    if compared(fingerprint) != compared(current):
        raise CacheStepRefused("fingerprint_mismatch", "the file was made otherwise")
    table = table_for(fingerprint)
    dimension = int(fingerprint["dimension"])
    report = ImportReport(
        table=table,
        fingerprint=fingerprint_hash(fingerprint),
        rows_in_file=_rows_in(path),
    )
    if backend.table_exists(table):
        mismatch = table_mismatch(backend, table, fingerprint)
        if mismatch is not None:
            raise CacheStepRefused(mismatch, "the table differs")
    elif not may_continue():
        # The lease may be another process's: nothing is changed.
        return _stopped(report)
    else:
        backend.ensure_cache_table(table, dimension, raw)
    since_maintenance = 0
    for batch in file_rows(path):
        if not may_continue():
            report.stopped = True
            break
        rows, refused = checked_rows(batch, dimension)
        report.refused_rows += refused
        if not rows:
            continue
        written = backend.add_cache_rows(table, rows)
        report.inserted += written.inserted
        report.present += written.present
        report.repeated += written.duplicates
        since_maintenance += written.inserted
        if since_maintenance >= ROWS_BETWEEN_MAINTENANCE and may_continue():
            # As in a build: keys looked up among rows outside the index
            # are slow.
            report.maintenance = maintenance_outcome(
                backend.maintain(table, _site_policy(), should_continue=may_continue)
            )
            since_maintenance = 0
    if not report.stopped and may_continue():
        report.maintenance = maintenance_outcome(
            backend.maintain(table, _site_policy(), should_continue=may_continue)
        )
    elif not report.stopped:
        report.stopped = True
    if report.stopped:
        _stopped(report)
    report.seconds = round(clock() - started, 1)
    return report


#: What a stopped import says to do: it goes on from where it stopped.
RUN_AGAIN = (
    "run import_file again with the same file: rows already in are left "
    "alone and the rest goes in"
)


def _rows_in(path: Path) -> int:
    import pyarrow.parquet as pq

    # From the file's footer: no row is read.
    return int(pq.ParquetFile(str(path)).metadata.num_rows)


def _stopped(report: ImportReport) -> ImportReport:
    report.stopped = True
    read = report.inserted + report.present + report.repeated + report.refused_rows
    report.rows_left = max(report.rows_in_file - read, 0)
    report.next_step = RUN_AGAIN
    return report


def _site_policy() -> MaintenancePolicy:
    # The default retention: only the writer reads a site's cache table.
    return MaintenancePolicy(retention_seconds=RETENTION_DEFAULT_SECONDS)


class _Writing:
    """The checks before a production step writes, and the lease while it
    does: the role, the directory against the ZODB and the backend first;
    the lease last (``take``), so that it is held only while writing."""

    def __init__(self, app: Any) -> None:
        from collective.lancedb.backend.shared import get_backend
        from collective.lancedb.config import Role
        from collective.lancedb.config import current_settings
        from collective.lancedb.indexing import lease
        from collective.lancedb.store import StoreCheck
        from collective.lancedb.store import check_store

        settings = current_settings()
        if settings.role is not Role.WRITER:
            raise CacheStepRefused(
                ROLE_NOT_WRITER, "set COLLECTIVE_LANCEDB_ROLE=writer"
            )
        self.db = app._p_jar.db()
        report = check_store(self.db, settings)
        if report.check is not StoreCheck.OK:
            raise CacheStepRefused(report.check.value)
        self.backend = get_backend(app._p_jar.root())
        self.owner = lease.new_writer_id()
        self.held = False

    def take(self) -> None:
        from collective.lancedb.indexing import lease

        got = lease.acquire(self.db, self.owner, now=time.time(), ttl=_LEASE_TTL)
        if got is None:
            raise CacheStepRefused(
                WRITER_RUNNING,
                "another process holds the writer lease; stop the writer and "
                "wait for its lease to expire",
            )
        self.held = True
        logger.info(
            "this process took the writer lease (previous holder: %s)", got.previous
        )

    def holds(self) -> bool:
        """Whether this process still holds the lease (read from the ZODB)."""
        from collective.lancedb.indexing import lease

        current = lease.read(self.db)
        return (
            current is not None
            and current.owner == self.owner
            and current.until > time.time()
        )

    def keepalive(self) -> Any:
        from collective.lancedb.indexing import lease

        return lease.lease_keepalive(
            self.db, self.owner, ttl=_LEASE_TTL, max_seconds=_KEEPALIVE_MAX_SECONDS
        )

    def release(self) -> None:
        from collective.lancedb.indexing import lease

        if self.held:
            lease.release(self.db, self.owner)
            self.held = False
        # The worker of this process, if any, looks for the tables again.
        forget_cache_uses()


#: As the worker's defaults.
_LEASE_TTL = 60.0
_KEEPALIVE_MAX_SECONDS = 1800.0


def _site_fingerprint(model_id: str) -> dict[str, Any]:
    """The fingerprint of the vectors the site's model makes in this
    process (the model is loaded to learn its revision)."""
    from collective.lancedb.embedding.provider import resolve_spec
    from collective.lancedb.embedding.provider import shared_provider

    spec = resolve_spec(model_id)
    engine = shared_provider(model_id, allow_download=False)
    engine.preload()
    fingerprint = fingerprint_of(spec, engine.revision())
    if fingerprint is None:
        raise CacheStepRefused(
            "revision_unknown", "the revision of the model is not known"
        )
    return fingerprint


def import_file(
    app: Any, path: str | Path, *, model_id: str = DEFAULT_MODEL
) -> ImportReport:
    """Put a cache file into the cache table of this site's directory.

    For ``zconsole``: the role ``writer``, a directory that matches the
    ZODB, and the writer lease (stop the writer first). ``model_id`` is the
    site's model (the default unless the site was set otherwise).
    """
    writing = _Writing(app)
    # The model is loaded before the lease is taken: loading may take
    # longer than the lease lasts.
    current = _site_fingerprint(model_id)
    file_fingerprint(Path(path))
    writing.take()
    try:
        with writing.keepalive() as keep:
            return run_import(
                writing.backend,
                Path(path),
                current,
                may_continue=lambda: keep.may_continue() and writing.holds(),
            )
    finally:
        writing.release()


def drop(app: Any, *, name: str | None = None, model_id: str = DEFAULT_MODEL) -> str:
    """Remove the cache table of the site's model, or the one named.

    For ``zconsole``, with the same checks as ``import_file``.
    """
    writing = _Writing(app)
    if name is None:
        table = table_for(_site_fingerprint(model_id))
    elif is_cache_table_name(name):
        table = TableName(name)
    else:
        raise CacheStepRefused("not_a_cache_table", name)
    writing.take()
    try:
        with writing.keepalive() as keep:
            if not (keep.may_continue() and writing.holds()):
                raise CacheStepRefused(WRITER_RUNNING, "the writer lease was lost")
            writing.backend.drop_table(table)
        return table
    finally:
        writing.release()


# -- command line ---------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m collective.lancedb.vector.cache")
    steps = parser.add_subparsers(dest="step", required=True)
    making = steps.add_parser("build", help="embed the texts of a copy of a directory")
    making.add_argument("source")
    making.add_argument("output")
    making.add_argument("--table", action="append")
    making.add_argument("--model", default=DEFAULT_MODEL)
    making.add_argument("--limit", type=int)
    making.add_argument(
        "--provider",
        choices=["cpu", "cuda"],
        default="cpu",
        help="cuda: embed on the GPU (ONNX Runtime's GPU build installed in "
        "this environment; refused when the model does not get the GPU)",
    )
    writing = steps.add_parser("export", help="write a cache table to a parquet file")
    writing.add_argument("directory")
    writing.add_argument("file")
    writing.add_argument("--table")
    return parser


def main(
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
) -> int:
    environ = os.environ if environ is None else environ
    out = sys.stdout if out is None else out
    try:
        options = _parser().parse_args(list(argv))
    except SystemExit as exc:
        return 2 if exc.code else 0
    if options.step == "build":
        if options.limit is not None and options.limit < 1:
            print("--limit must be 1 or more", file=out)
            return 2
        return build(options, environ, out)
    return export(options, out)


__all__ = [
    "BuildReport",
    "CacheStepRefused",
    "ExportReport",
    "ImportReport",
    "drop",
    "import_file",
    "main",
    "run_build",
    "run_export",
    "run_import",
]
