"""What the status page shows: collected from the parts that know it.

Every item is read on its own; an item that cannot be read is listed in
``unreadable`` and the others are still shown. The page is for people who
manage the site: it shows counts that include unpublished content and the
writer's host name, but never uids, text or principals. A site without
this add-on's profile is not touched: neither the backend nor the outbox
is opened.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import time
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ZODB.POSException import ConflictError

from collective.lancedb.indexing.versions import contract_behind
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import requests

#: Every warning the page may show (the documentation lists them all).
WARNINGS: frozenset[str] = frozenset(
    {
        "manifest_missing",
        "manifest_broken",
        "rebuild_needed",
        "schema_mismatch",
        "writes_held",
        "contract_behind",
        "rebuild_failed",
        "orphan_tables",
        "unverified_pair",
        "pair_out_of_range",
        "pair_differs_from_writer",
        "writer_blocked",
        "keepalive_exceeded",
        "retention_below_reader_bound",
        "segments_high",
        "fragments_high",
        "reader_stale",
        "duplicates_found",
        "outbox_dead",
        "request_not_taken",
        "composite_index_hides_acl",
        "index_not_replaced",
        "role_none",
        # Vector search.
        "vector_not_installed",
        "embedding_threads_not_set",
        "model_mismatch",
        "embedding_unavailable",
        "model_cache_not_set",
        "vectorize_failed",
        "vector_missed",
        "vector_backlog_stalled",
        "vector_index_due",
    }
)
#: What the status shows of a rebuild.
REBUILD_SHOWN = ("seq", "started_at", "copied", "failed_reason")
#: Seconds after which an action asked for and not taken is a warning.
REQUEST_WAIT = 60
#: Segments of one index above which merging is overdue.
SEGMENTS_HIGH = 50
SETTINGS_PREFIX = "collective.lancedb"


def held_note(value: object) -> str:
    """The line the page shows while writing is paused (the ``writes_held``
    item), or an empty one."""
    if not isinstance(value, Mapping) or not value.get("reason"):
        return ""
    return (
        f"Writing to the table is paused ({value['reason']}): saved documents"
        " wait in the queue. Optimize the table is only scheduled; it runs"
        " after the pause ends."
    )


@dataclass(frozen=True)
class StatusReport:
    values: Mapping[str, object]
    warnings: tuple[str, ...]
    #: Items that could not be read.
    unreadable: tuple[str, ...]


def plain(value: Any) -> Any:
    """Built-in types only (for the page and for tests)."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [plain(item) for item in value]
    return value


def installed(site: Any) -> bool:
    """Whether the add-on's profile is in the site (its settings are)."""
    registry = getattr(site, "portal_registry", None)
    return registry is not None and f"{SETTINGS_PREFIX}.retention_seconds" in (
        registry.records
    )


class _Collector:
    def __init__(self, site: Any, now: float) -> None:
        self.site = site
        self.now = now
        self.values: dict[str, object] = {}
        self.warnings: list[str] = []
        self.unreadable: list[str] = []

    def item(self, key: str, read: Callable[[], object]) -> None:
        try:
            self.values[key] = read()
        except ConflictError:
            raise
        except Exception:
            self.unreadable.append(key)

    def warn(self, code: str) -> None:
        assert code in WARNINGS, code
        if code not in self.warnings:
            self.warnings.append(code)


def collect_status(site: Any, *, now: float | None = None) -> StatusReport:
    c = _Collector(site, time.time() if now is None else now)
    if not installed(site):
        return StatusReport({"installed": False}, (), ())
    c.values["installed"] = True
    _worker(c)
    _zodb_items(c)
    _manifest_items(c)
    _lance_items(c)
    _settings(c)
    _search_items(c)
    _vector_items(c)
    return StatusReport(dict(c.values), tuple(c.warnings), tuple(c.unreadable))


def _worker(c: _Collector) -> None:
    from collective.lancedb.config import Role
    from collective.lancedb.config import current_settings
    from collective.lancedb.indexing.runner import current_worker
    from collective.lancedb.site import site_id_of

    def read() -> object:
        role = current_settings().role
        if role is Role.NONE:
            c.warn("role_none")
        worker = current_worker()
        if worker is None:
            return {"role": role.value, "running": False}
        status = plain(worker.status())
        if status.get("blocked_reason") or site_id_of(c.site) in status.get(
            "site_blocked", {}
        ):
            c.warn("writer_blocked")
        if status.get("keepalive_exceeded"):
            c.warn("keepalive_exceeded")
        compat = (status.get("compat") or {}).get("status")
        if compat == "unverified":
            c.warn("unverified_pair")
        elif compat == "out_of_range":
            c.warn("pair_out_of_range")
        scan = status.get("last_duplicate_scan")
        if scan and scan.get("duplicated"):
            c.warn("duplicates_found")
            # Counts only: the uids stay out of the page.
            scan["duplicated"] = len(scan["duplicated"])
        return status

    c.item("worker", read)


def _zodb_items(c: _Collector) -> None:
    from collective.lancedb.catalog import build_store
    from collective.lancedb.indexing import lease
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import get_writer_state

    def read_lease() -> object:
        return plain(lease.read(c.site._p_jar.db()))

    def read_outbox() -> object:
        outbox = get_outbox(c.site)
        if outbox is None:
            raise LookupError("no outbox")
        stats = plain(outbox.stats())
        if stats["dead"]:
            c.warn("outbox_dead")
        progress = outbox.build_progress()
        stats["build"] = None if progress is None else plain(progress)
        # The site requires a newer extraction contract than this code's:
        # workers of this code leave it alone.
        stats["required_body_contract"] = int(outbox.required_body_contract)
        # The documents reconciliation: the pass under way
        # and the figures of the last one.
        stats["reconcile"] = {
            "cursor": outbox.reconcile_cursor,
            "started_at": outbox.reconcile_started_at,
            "last_pass": plain(outbox.reconcile_last_pass),
        }
        if contract_behind(outbox):
            c.warn("contract_behind")
        return stats

    def read_index_type() -> object:
        index = c.site.portal_catalog._catalog.indexes.get("SearchableText")
        from collective.lancedb.catalog.interfaces import ILanceTextIndex

        if index is None or not ILanceTextIndex.providedBy(index):
            c.warn("index_not_replaced")
        return None if index is None else index.meta_type

    def read_published() -> object:
        state = get_writer_state(c.site)
        return None if state is None else plain(state.published())

    c.item("lease", read_lease)
    c.item("outbox", read_outbox)
    c.item("index_type", read_index_type)
    c.item("build_state", lambda: plain(build_store.load(c.site)))
    c.item("published", read_published)

    def read_pair() -> object:
        # Hosts with different lancedb and pylance pairs open the same
        # tables: logged once by the search, shown here for as
        # long as it lasts.
        from collective.lancedb.compat import check_installed
        from collective.lancedb.store import read_binding

        own = check_installed()
        binding = read_binding(c.site._p_jar.root())
        writer = None
        if binding is not None and binding.lancedb and binding.pylance:
            writer = {"lancedb": binding.lancedb, "pylance": binding.pylance}
            if (binding.lancedb, binding.pylance) != (own.lancedb, own.pylance):
                c.warn("pair_differs_from_writer")
        return {
            "this_process": {"lancedb": own.lancedb, "pylance": own.pylance},
            "writer": writer,
        }

    c.item("pair", read_pair)


def _manifest_items(c: _Collector) -> None:
    from zope.annotation.interfaces import IAnnotations

    try:
        record = manifest.read(c.site)
    except manifest.ManifestBroken:
        c.warn("manifest_broken")
        c.unreadable.append("manifest")
        record = None
    else:
        drift = manifest.check_drift(record, manifest.current_versions())
        if drift.manifest_missing:
            c.warn("manifest_missing")
        if drift.kind == "index":
            c.warn("rebuild_needed")
        elif drift.kind in ("columns", "schema"):
            c.warn("schema_mismatch")
        c.values["manifest"] = {
            "versions": plain(record.versions if record else None),
            "stale": plain(drift.stale),
            "kind": drift.kind,
            "manifest_missing": drift.manifest_missing,
        }
    rebuild = dict(IAnnotations(c.site).get(manifest.REBUILD_KEY) or {})
    # The cursor is a uid: never shown.
    c.values["rebuild"] = (
        {key: rebuild.get(key) for key in REBUILD_SHOWN} if rebuild else None
    )
    if rebuild.get("failed_reason"):
        c.warn("rebuild_failed")
    # Kept apart: ``rebuild`` stays null once a rebuild switched or was
    # discarded.
    from collective.lancedb.maintenance.rebuild import last_outcome

    c.values["rebuild_last"] = last_outcome(c.site)

    def read_held() -> object:
        held = manifest.writes_held(c.site)
        if held is None:
            return None
        c.warn("writes_held")
        started = rebuild.get("started_at") if held == "rebuild" else None
        since = None if started is None else c.now - float(started)
        return {"reason": held, "seconds": since}

    c.item("writes_held", read_held)

    def read_requests() -> object:
        waiting = requests.pending(c.site)
        if any(c.now - at >= REQUEST_WAIT for at in waiting.values()):
            c.warn("request_not_taken")
        return {
            "pending": {name: c.now - at for name, at in waiting.items()},
            "last": requests.last_result(c.site),
            "results": requests.results(c.site),
        }

    c.item("requests", read_requests)


def _lance_items(c: _Collector) -> None:
    from collective.lancedb.backend.schema import documents_table_seq
    from collective.lancedb.backend.schema import is_cache_table_name
    from collective.lancedb.backend.shared import freshness_tracker
    from collective.lancedb.backend.shared import get_backend
    from collective.lancedb.site import site_id_of

    try:
        active = manifest.active_table(c.site)
        previous = manifest.previous_table(c.site)
        building = manifest.build_table(c.site)
        record = manifest.read(c.site)
    except manifest.ManifestBroken:
        for key in ("tables", "rows", "unindexed_rows", "index_segments"):
            c.unreadable.append(key)
        return
    tables: dict[str, object] = {
        "active": active,
        "previous": previous,
        "build": building,
        "rollback_until": record.rollback_until if record else None,
    }
    c.values["tables"] = tables
    c.item("freshness", lambda: plain(freshness_tracker().report(active)))
    freshness = c.values.get("freshness")
    if isinstance(freshness, Mapping) and freshness.get("state") == "stale":
        c.warn("reader_stale")
    try:
        backend = get_backend(c.site._p_jar.root())
    except ConflictError:
        raise
    except Exception:
        for key in ("tables.unused", "rows", "unindexed_rows", "index_segments"):
            c.unreadable.append(key)
        return

    def read_unused() -> object:
        site_id = site_id_of(c.site)
        names = backend.list_tables()
        # The vector caches of the directory: not this site's, not unused.
        tables["vector_caches"] = [name for name in names if is_cache_table_name(name)]
        found = manifest.unused_tables(c.site, backend, names=names)
        nothing_recorded = record is None or record.active == 0
        for name in found:
            seq = documents_table_seq(name, site_id)
            if nothing_recorded and seq is not None and seq >= 2:
                c.warn("orphan_tables")
        return found

    try:
        tables["unused"] = read_unused()
    except ConflictError:
        raise
    except Exception:
        c.unreadable.append("tables.unused")
    try:
        tables["fragments"] = _fragments(c, backend, active)
    except ConflictError:
        raise
    except Exception:
        c.unreadable.append("tables.fragments")
    c.item("rows", lambda: backend.count_rows(active))
    c.item("unindexed_rows", lambda: backend.unindexed_rows(active))

    def read_segments() -> object:
        segments = backend.index_segments(active)
        if any(count > SEGMENTS_HIGH for count in segments.values()):
            c.warn("segments_high")
        return dict(segments)

    c.item("index_segments", read_segments)


def _settings(c: _Collector) -> None:
    from collective.lancedb.interfaces import retention_reader_bound

    def read() -> object:
        records = c.site.portal_registry.records
        retention = int(records[f"{SETTINGS_PREFIX}.retention_seconds"].value)
        bound = retention_reader_bound()
        if retention < bound:
            c.warn("retention_below_reader_bound")
        return {
            "retention_seconds": retention,
            "optimize_rows": int(records[f"{SETTINGS_PREFIX}.optimize_rows"].value),
            "retention_reader_bound": bound,
        }

    c.item("settings", read)


def _search_items(c: _Collector) -> None:
    from collective.lancedb.declare import counts
    from collective.lancedb.security.composite import composite_hides_acl

    c.values["reason_counts"] = counts()

    def read_composite() -> object:
        hides = composite_hides_acl(c.site.portal_catalog)
        if hides:
            c.warn("composite_index_hides_acl")
        return hides

    c.item("composite_index_hides_acl", read_composite)


#: The variable the embedding library reads for its model directory.
MODEL_CACHE_ENV = "FASTEMBED_CACHE_PATH"


#: fragments_high's margin, in rounds of ``optimize_writes``.
FRAGMENTS_HIGH_FACTOR = 2


def fragments_high(
    count: int, *, optimize_writes: int, rows: int, target_rows: int
) -> bool:
    """Whether a table holds more fragments than its maintenance usually
    leaves: a guide that an optimization may have been missed or may not
    finish, not a proof of it.

    An optimization joins the small fragments only; fragments of
    ``target_rows`` rows (``compact_target_rows``) or more stay, about one
    per ``target_rows`` rows of the table, plus one for the rest. The next
    optimization comes after ``optimize_writes`` writes, each adding a
    fragment. The threshold is that many large fragments plus
    ``FRAGMENTS_HIGH_FACTOR`` rounds of writes: one round of margin over
    what a working table holds just before its next optimization. Tables
    whose fragments are uneven can still cross it while maintenance works,
    and a table can stay under it while maintenance fails: the status page
    shows the optimization's last result next to the button.
    """
    threshold = FRAGMENTS_HIGH_FACTOR * optimize_writes + rows // target_rows
    return count > threshold


def _fragments(c: _Collector, backend: Any, active: Any) -> dict[str, int]:
    """The fragments of the active table and, for a site with a vector
    record, of its chunks table. ``fragments_high`` when
    maintenance was missed (see ``fragments_high``)."""
    from collective.lancedb.backend.errors import TableMissing
    from collective.lancedb.backend.records import MaintenancePolicy
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.indexing.upkeep import UpkeepSettings
    from collective.lancedb.site import site_id_of
    from collective.lancedb.vector.state import state_of

    found = {"active": int(backend.fragment_count(active))}
    rows = {"active": int(backend.count_rows(active))}
    if state_of(c.site) is not None:
        chunks = chunks_table_name(site_id_of(c.site))
        try:
            found["chunks"] = int(backend.fragment_count(chunks))
            rows["chunks"] = int(backend.count_chunks(chunks))
        except TableMissing:
            # Made the first time vector search runs.
            found["chunks"] = rows["chunks"] = 0
    writes = UpkeepSettings().optimize_writes
    # The worker optimizes with the default compaction target.
    target = MaintenancePolicy(retention_seconds=900).compact_target_rows
    if any(
        fragments_high(
            count, optimize_writes=writes, rows=rows[name], target_rows=target
        )
        for name, count in found.items()
    ):
        c.warn("fragments_high")
    return found


def _vector_items(c: _Collector) -> None:
    """Vector search, read without loading the model.

    The warnings about this host (no extra, no thread count, no model
    directory, a model that failed to load) are shown only while vector
    search is on: a site that searches by keyword only has nothing to fix.
    What the record says (failures, a comparison due, documents waiting)
    is shown whenever there is a record.
    """
    from collective.lancedb.embedding import provider
    from collective.lancedb.embedding.contract import check
    from collective.lancedb.embedding.contract import contract_of
    from collective.lancedb.embedding.contract import to_record
    from collective.lancedb.embedding.models import UnknownModel
    from collective.lancedb.vector import service as vector_service
    from collective.lancedb.vector import vectorize
    from collective.lancedb.vector.rerank import rerank_counts
    from collective.lancedb.vector.state import state_of

    enabled, model_id = vectorize.vector_settings(c.site)
    installed = provider.fastembed_available()
    try:
        threads = provider.embedding_threads(os.environ)
    except Exception:
        threads = None
    blocker = vectorize.current_blocker(enabled)
    cache_set = bool(os.environ.get(MODEL_CACHE_ENV, "").strip())
    state = state_of(c.site)
    shown: dict[str, object] = {
        "installed": installed,
        "enabled": enabled,
        "threads": threads,
        "embed_blocker": blocker,
        "search_reason": None,
        "model_id": model_id,
        "record": state is not None,
        "state": None,
        "contract": None,
        "contract_check": None,
        "reset_pending": None,
        "cursor": None,
        "chunks": None,
        "pending": None,
        "failed": None,
        "missed": None,
        "backlog_stalled": False,
        "after_apply_failures": None,
        "last_error": None,
        "truncated_docs": None,
        "engine_state": None,
        "engine_failure": None,
        "model_revision": None,
        "model_cache_set": cache_set,
        "cache": _vector_cache(c, model_id),
        "index": None,
        "index_due": False,
        "index_building_since": None,
    }
    c.values["vector"] = shown
    answered, fallbacks = vector_service.site_search_counts()
    shown["site_search_answered"] = answered
    shown["site_search_fallbacks"] = fallbacks
    applied, ignored = rerank_counts()
    shown["rerank_applied"] = applied
    shown["rerank_ignored"] = ignored
    try:
        # What a vector search would answer, without loading the model.
        shown["search_reason"] = vector_service.search_unavailable_reason(c.site)
    except ConflictError:
        raise
    except Exception:
        c.unreadable.append("vector.search_reason")
    if enabled:
        if not installed:
            c.warn("vector_not_installed")
        elif threads is None:
            c.warn("embedding_threads_not_set")
        if installed and not cache_set:
            c.warn("model_cache_not_set")
    if installed and threads is not None:
        try:
            engine = provider.shared_provider(model_id, allow_download=False)
        except (provider.EmbeddingUnavailable, UnknownModel):
            engine = None
        if engine is not None:
            # Its state only: the page never loads the model.
            shown["engine_state"] = engine.state()
            shown["engine_failure"] = engine.failure()
            shown["model_revision"] = engine.revision()
            if enabled and shown["engine_state"] == "failed":
                c.warn("embedding_unavailable")
    if state is None:
        return
    pending = len(state.pending)
    failed = len(state.failed)
    try:
        current = contract_of(provider.resolve_spec(model_id))
    except UnknownModel:
        current = None
    recorded = state.contract
    shown.update(
        {
            "state": state.state,
            "contract": None if recorded is None else to_record(recorded),
            "contract_check": (
                None
                if recorded is None
                else "model_mismatch"
                if current is None
                else check(recorded, current)
            ),
            "reset_pending": state.reset_pending,
            # Whether the first embedding is under way; the uid stays out.
            "cursor": bool(state.cursor_uid),
            # Embedding or comparing every document; with state ready, the
            # table answers meanwhile.
            "scanning": state.scanning,
            "pending": pending,
            "failed": failed,
            "missed": state.missed,
            "backlog_stalled": pending > 0 and blocker is not None,
            "after_apply_failures": state.after_apply_failures,
            "last_error": state.last_error,
            "truncated_docs": state.truncated_docs,
            # Beside ``index``, which stays null while no index exists.
            "index_building_since": state.index_building_since,
        }
    )
    if enabled and shown["contract_check"] == "model_mismatch":
        c.warn("model_mismatch")
    if failed:
        c.warn("vectorize_failed")
    if state.missed:
        c.warn("vector_missed")
    if shown["backlog_stalled"]:
        c.warn("vector_backlog_stalled")
    _vector_chunks(c, shown)


def _vector_cache(c: _Collector, model_id: str) -> dict[str, object]:
    """The vector cache as this process uses it. Only the writer embeds,
    so only the writer looks it up."""
    from collective.lancedb.backend.schema import cache_table_name
    from collective.lancedb.config import Role
    from collective.lancedb.config import current_settings
    from collective.lancedb.vector.cache import IGNORED
    from collective.lancedb.vector.cache import peek_cache_use

    shown: dict[str, object] = {
        "state": None,
        "reason": None,
        "rows": None,
        "fingerprint": None,
        "used": 0,
        "checked": 0,
        "missed": 0,
        "rejected": 0,
    }
    try:
        role = current_settings().role
    except Exception:
        c.unreadable.append("vector.cache")
        return shown
    if role is not Role.WRITER:
        shown["state"] = IGNORED
    else:
        from collective.lancedb.backend.shared import peek_backend

        use = peek_cache_use(peek_backend(), model_id)
        if use is not None:
            shown.update(use.shown())
    tables = c.values.get("tables")
    caches = tables.get("vector_caches") if isinstance(tables, Mapping) else None
    own = shown.get("fingerprint")
    shown["other_tables"] = (
        None
        if not isinstance(caches, list)
        else sum(
            1
            for name in caches
            if not (isinstance(own, str) and name == cache_table_name(own))
        )
    )
    return shown


def _vector_chunks(c: _Collector, shown: dict[str, object]) -> None:
    from collective.lancedb.backend.errors import TableMissing
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.backend.shared import get_backend
    from collective.lancedb.site import site_id_of

    try:
        backend = get_backend(c.site._p_jar.root())
        table = chunks_table_name(site_id_of(c.site))
        try:
            shown["chunks"] = backend.count_chunks(table)
        except TableMissing:
            # Made the first time vector search runs.
            shown["chunks"] = 0
            return
    except ConflictError:
        raise
    except Exception:
        c.unreadable.append("vector.chunks")
        return
    _vector_index(c, shown, backend, table)


def _vector_index(
    c: _Collector, shown: dict[str, object], backend: Any, table: Any
) -> None:
    """The approximate index of the vectors, and whether the action that
    makes it is due: no index, a ready table, enough rows. A warning while
    it is due and not being made; after Build the vectors again, the index
    is made again by hand."""
    from collective.lancedb.backend import vector_index

    try:
        found = backend.vector_index_state(table)
    except ConflictError:
        raise
    except Exception:
        c.unreadable.append("vector.index")
        return
    shown["index"] = None if found is None else dataclasses.asdict(found)
    chunks = shown["chunks"]
    shown["index_due"] = (
        found is None
        and shown["state"] == "ready"
        and isinstance(chunks, int)
        and chunks >= vector_index.MIN_ROWS
    )
    if shown["index_due"] and shown.get("index_building_since") is None:
        c.warn("vector_index_due")
