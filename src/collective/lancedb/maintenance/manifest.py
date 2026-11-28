"""The manifest: which documents table a site uses, and what built it.

Three persistent mappings are kept in the site's annotations, created at
install:

- ``MANIFEST_KEY``: the table numbers and the versions of the code that
  built the tables. Every search reads it.
- ``REBUILD_KEY``: the progress of a rebuild, written by the worker.
- ``REQUESTS_KEY``: actions asked for on the status page, and their results.

They are kept apart so that the mapping every search reads is not
invalidated on each tick of a rebuild or by each POST.

The manifest mapping is a plain ``PersistentMapping`` holding built-in
types only, and must stay a type without conflict resolution: when two
transactions write it at once, the later commit fails with
``ConflictError``. A restart racing with the worker's clearing of
``fresh_pending`` relies on that, as do the switch, the rollback and the
record of a finished build.

New table numbers come from ``allocate_seq`` alone and are never reused.
This module reaches LanceDB only through the table names it returns.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace
from functools import cache
from typing import Any
from typing import Literal

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import SCHEMA_VERSION
from collective.lancedb.backend.schema import IndexSpec
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import documents_table_seq
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.indexing.plone import EXTRACTOR_VERSION
from collective.lancedb.site import site_id_of
from collective.lancedb.text.normalize import NORMALIZE_VERSION
from collective.lancedb.text.normalize import unicode_version

logger = logging.getLogger(__name__)

MANIFEST_KEY = "collective.lancedb.manifest"
REBUILD_KEY = "collective.lancedb.rebuild"
#: The last outcome of a rebuild, kept after the record above is cleared.
#: Empty until a rebuild ends; a site installed before it has none until
#: then.
REBUILD_LAST_KEY = "collective.lancedb.rebuild_last"
REQUESTS_KEY = "collective.lancedb.requests"
KEYS = (MANIFEST_KEY, REBUILD_KEY, REQUESTS_KEY, REBUILD_LAST_KEY)

#: How long the table before a switch is kept for a rollback.
ROLLBACK_KEEP_SECONDS = 7 * 86400

VERSION_KEYS: tuple[str, ...] = (
    "schema",
    "columns",
    "index_config",
    "normalizer",
    "extractor",
)
_INDEX_KEYS = ("index_config", "normalizer", "extractor")

DriftKind = Literal["none", "index", "columns", "schema"]
Held = Literal["rebuild", "columns", "schema"]


@dataclass(frozen=True)
class TableVersions:
    schema: str
    columns: str
    index_config: str
    normalizer: str
    extractor: str


@dataclass(frozen=True)
class ManifestRecord:
    """The manifest as read (not the stored form)."""

    #: 0 when nothing was recorded yet; read table numbers through
    #: ``effective_seq``.
    active: int
    previous: int
    #: The highest table number handed out so far; it never goes down.
    last_seq: int
    #: True until the worker has made the active table again from empty.
    fresh_pending: bool
    rollback_until: float | None
    versions: TableVersions | None
    previous_versions: TableVersions | None


class ManifestBroken(Exception):
    """The mapping is there but a field is missing or of the wrong type."""


class ManifestMissing(Exception):
    """A write needs the mappings, which are made at install."""


@dataclass(frozen=True)
class Drift:
    manifest_missing: bool
    #: key -> (recorded, current)
    stale: Mapping[str, tuple[str, str]]
    kind: DriftKind


# -- versions ---------------------------------------------------------------


def _hash(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def columns_hash() -> str:
    """The names and types of the columns of the documents table."""
    return _hash([[field.name, str(field.type)] for field in table_schema()])


#: The columns hash of the version before the dates (``DATE_FIELDS``): the
#: one change of columns that is brought up to date in place instead of
#: refused. Fixed here, never computed from the schema of this version.
PREVIOUS_COLUMNS_HASH = "8a0c873a8f579cc7"


def index_config_hash(plan: tuple[IndexSpec, ...]) -> str:
    """The index plan, independent of the order of keys and indexes.

    Query-time column weights are not part of it: changing them changes
    the ranking only and needs no new table.
    """
    return _hash(
        sorted(
            [spec.column, spec.kind, {k: v for k, v in spec.options.items()}]
            for spec in plan
        )
    )


@cache
def _code_versions() -> tuple[str, str, str, str]:
    return (
        SCHEMA_VERSION,
        columns_hash(),
        index_config_hash(INDEX_PLAN),
        f"{NORMALIZE_VERSION}/{unicode_version()}",
    )


def extractor_version() -> str:
    """The version of the text extraction."""
    return EXTRACTOR_VERSION


def current_versions() -> TableVersions:
    schema, columns, index_config, normalizer = _code_versions()
    return TableVersions(
        schema=schema,
        columns=columns,
        index_config=index_config,
        normalizer=normalizer,
        extractor=extractor_version(),
    )


# -- storage ----------------------------------------------------------------


def _annotations(site: Any) -> MutableMapping[str, Any]:
    from zope.annotation.interfaces import IAnnotations

    return IAnnotations(site)  # type: ignore[no-any-return]


def create_mappings(site: Any) -> None:
    """Create the three mappings that are missing (install, profile run)."""
    from persistent.mapping import PersistentMapping

    annotations = _annotations(site)
    if MANIFEST_KEY not in annotations:
        annotations[MANIFEST_KEY] = PersistentMapping(
            {
                "active": 0,
                "previous": 0,
                "last_seq": 0,
                "fresh_pending": False,
                "rollback_until": None,
                "versions": None,
                "previous_versions": None,
            }
        )
    for key in (REBUILD_KEY, REQUESTS_KEY, REBUILD_LAST_KEY):
        if key not in annotations:
            annotations[key] = PersistentMapping()


def remove_mappings(site: Any) -> None:
    annotations = _annotations(site)
    for key in KEYS:
        annotations.pop(key, None)


def _mapping(site: Any, key: str) -> MutableMapping[str, Any] | None:
    found = _annotations(site).get(key)
    return found


def _writable(site: Any) -> MutableMapping[str, Any]:
    found = _mapping(site, MANIFEST_KEY)
    if found is None:
        raise ManifestMissing("the manifest is made at install")
    return found


def _int(stored: Mapping[str, Any], key: str) -> int:
    value = stored.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ManifestBroken(key)
    return value


def _versions(stored: Mapping[str, Any], key: str) -> TableVersions | None:
    value = stored.get(key, ...)
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != set(VERSION_KEYS):
        raise ManifestBroken(key)
    if not all(isinstance(value[name], str) for name in VERSION_KEYS):
        raise ManifestBroken(key)
    return TableVersions(**{name: value[name] for name in VERSION_KEYS})


def _decode(stored: Mapping[str, Any]) -> ManifestRecord:
    fresh = stored.get("fresh_pending")
    if not isinstance(fresh, bool):
        raise ManifestBroken("fresh_pending")
    until = stored.get("rollback_until", ...)
    if until is not None and (
        isinstance(until, bool) or not isinstance(until, int | float)
    ):
        raise ManifestBroken("rollback_until")
    return ManifestRecord(
        active=_int(stored, "active"),
        previous=_int(stored, "previous"),
        last_seq=_int(stored, "last_seq"),
        fresh_pending=fresh,
        rollback_until=None if until is None else float(until),
        versions=_versions(stored, "versions"),
        previous_versions=_versions(stored, "previous_versions"),
    )


def _encode(record: ManifestRecord) -> dict[str, Any]:
    values = asdict(record)
    for key in ("versions", "previous_versions"):
        if values[key] is not None:
            values[key] = dict(values[key])
    return values


def _store(site: Any, record: ManifestRecord) -> None:
    stored = _writable(site)
    for key, value in _encode(record).items():
        if stored.get(key, ...) != value:
            stored[key] = value


def read(site: Any) -> ManifestRecord | None:
    """The manifest; None before install. Raises ``ManifestBroken``."""
    stored = _mapping(site, MANIFEST_KEY)
    if stored is None:
        return None
    if not isinstance(stored, Mapping):
        raise ManifestBroken("manifest")
    return _decode(stored)


def _read_for_write(site: Any) -> ManifestRecord:
    _writable(site)
    record = read(site)
    assert record is not None
    return record


def _rebuild_seq(site: Any) -> int:
    stored = _mapping(site, REBUILD_KEY)
    if not stored:
        return 0
    seq = stored.get("seq", 0)
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ManifestBroken("rebuild seq")
    return seq


def _rebuild_failed(site: Any) -> bool:
    stored = _mapping(site, REBUILD_KEY)
    return bool(stored and stored.get("failed_reason"))


# -- table numbers ----------------------------------------------------------


def effective_seq(record: ManifestRecord | None) -> int:
    """The active table's number; "nothing recorded" reads as table 1."""
    if record is None or record.active == 0:
        return 1
    return record.active


def allocate_seq(site: Any) -> int:
    """Hand out a table number never used before, and record it.

    ``active + 1`` may be the previous table after a rollback, or the
    table of a failed or discarded rebuild.
    """
    record = _read_for_write(site)
    seq = (
        max(
            record.last_seq,
            effective_seq(record),
            record.previous,
            _rebuild_seq(site),
        )
        + 1
    )
    _store(site, replace(record, last_seq=seq))
    return seq


def fresh_pending(site: Any) -> bool:
    record = read(site)
    return record is not None and record.fresh_pending


def clear_fresh_pending(site: Any) -> None:
    """The worker made the active table again from empty (its own
    transaction, nothing else in it)."""
    record = _read_for_write(site)
    if record.fresh_pending:
        _store(site, replace(record, fresh_pending=False))


# -- table names ------------------------------------------------------------


def active_table(site: Any) -> TableName:
    return documents_table_name(site_id_of(site), effective_seq(read(site)))


def previous_table(site: Any) -> TableName | None:
    record = read(site)
    if record is None or record.previous == 0:
        return None
    return documents_table_name(site_id_of(site), record.previous)


def build_table(site: Any) -> TableName | None:
    seq = _rebuild_seq(site)
    if seq == 0:
        return None
    return documents_table_name(site_id_of(site), seq)


def unused_tables(
    site: Any, backend: Any, *, names: Sequence[str] | None = None
) -> list[TableName]:
    """This site's documents tables that are neither active, previous nor
    the rebuild's: what deleting unused tables removes.

    A name counts only when it has exactly the form of this site's table
    names; a prefix is not enough, since another site's key may start with
    this site's key. ``names`` is a listing of the directory already read.
    """
    site_id = site_id_of(site)
    used = {active_table(site), previous_table(site), build_table(site)}
    listed = backend.list_tables() if names is None else names
    return sorted(
        TableName(name)
        for name in listed
        if documents_table_seq(name, site_id) is not None and name not in used
    )


# -- writes -----------------------------------------------------------------


def record_first_build(site: Any) -> None:
    """The first build ended: table 1 holds what the current code wrote."""
    record = _read_for_write(site)
    if record.active != 0:
        return
    _store(
        site,
        replace(
            record,
            active=1,
            last_seq=max(record.last_seq, 1),
            versions=current_versions(),
        ),
    )


def record_reindex_done(site: Any) -> None:
    """Every document was written again: only the extraction changed."""
    record = _read_for_write(site)
    if record.versions is None:
        return
    versions = replace(record.versions, extractor=current_versions().extractor)
    _store(site, replace(record, versions=versions))


def record_switch(site: Any, seq: int, *, now: float) -> None:
    """A rebuild's table becomes the active one.

    A rebuild copies rows and reads no content, so the extraction version
    is the one of the table it copied.
    """
    record = _read_for_write(site)
    current = current_versions()
    extractor = (
        record.versions.extractor if record.versions is not None else current.extractor
    )
    _store(
        site,
        replace(
            record,
            active=seq,
            previous=effective_seq(record),
            last_seq=max(record.last_seq, seq),
            rollback_until=now + ROLLBACK_KEEP_SECONDS,
            versions=replace(current, extractor=extractor),
            previous_versions=record.versions,
        ),
    )


def record_rollback(site: Any, *, now: float) -> None:
    """The previous table becomes the active one again, and the other way."""
    record = _read_for_write(site)
    if record.previous == 0:
        raise ValueError("there is no previous table")
    _store(
        site,
        replace(
            record,
            active=record.previous,
            previous=effective_seq(record),
            rollback_until=now + ROLLBACK_KEEP_SECONDS,
            versions=record.previous_versions,
            previous_versions=record.versions,
        ),
    )


def record_restart(site: Any) -> int:
    """A new build from empty goes to a new table: its number is returned.

    The new table is written by the current code, so all versions are the
    current ones; the worker makes it again from empty before any write.
    """
    seq = allocate_seq(site)
    record = _read_for_write(site)
    _store(
        site,
        replace(
            record,
            active=seq,
            previous=0,
            fresh_pending=True,
            rollback_until=None,
            versions=current_versions(),
            previous_versions=None,
        ),
    )
    return seq


def drop_previous_record(site: Any) -> None:
    record = _read_for_write(site)
    _store(
        site,
        replace(record, previous=0, rollback_until=None, previous_versions=None),
    )


def on_build_finished(site: Any) -> None:
    """Record a finished build (first build or a full reindex).

    A site without the mappings (installed before they existed) has
    nothing to record into; it is reported as ``manifest_missing``. A
    manifest that cannot be read is logged and left as it is.
    """
    try:
        record = read(site)
    except ManifestBroken:
        # Raising would abort every tick and the build would never end; the
        # status page reports the broken manifest and searches stay off.
        logger.warning("the manifest of %s cannot be read", site_id_of(site))
        return
    if record is None:
        return
    if record.active == 0:
        record_first_build(site)
    else:
        record_reindex_done(site)


# -- drift and holding writes -------------------------------------------------

_HEAVIER: dict[str, int] = {"none": 0, "index": 1, "columns": 2, "schema": 3}


def check_drift(record: ManifestRecord | None, current: TableVersions) -> Drift:
    if record is None or record.versions is None:
        return Drift(manifest_missing=True, stale={}, kind="none")
    recorded = asdict(record.versions)
    now = asdict(current)
    stale = {
        key: (recorded[key], now[key])
        for key in VERSION_KEYS
        if recorded[key] != now[key]
    }
    kind: DriftKind = "none"
    for key in stale:
        found: DriftKind = (
            "schema" if key == "schema" else "columns" if key == "columns" else "index"
        )
        if _HEAVIER[found] > _HEAVIER[kind]:
            kind = found
    return Drift(manifest_missing=False, stale=stale, kind=kind)


def columns_migratable(site: Any) -> bool:
    """Whether the active table's record differs from the code in its
    columns only, and is of the version before the dates: searched as it
    is, and written once the writer has added the dates."""
    return _migratable(read(site))


def _migratable(record: ManifestRecord | None) -> bool:
    drift = check_drift(record, current_versions())
    if drift.kind != "columns":
        return False
    columns = drift.stale.get("columns")
    return columns is not None and columns[0] == PREVIOUS_COLUMNS_HASH


def record_columns_migrated(site: Any) -> bool:
    """The dates were added to the active table: its record gets this
    version's columns, and nothing else (the rows were not extracted
    again). False, changing nothing, unless the record was migratable."""
    record = _read_for_write(site)
    if not _migratable(record):
        return False
    assert record.versions is not None
    versions = replace(record.versions, columns=current_versions().columns)
    _store(site, replace(record, versions=versions))
    return True


def writes_held(site: Any) -> Held | None:
    """Why the worker must not write this site's table now, or None.

    A rebuild in progress holds writes; a failed one does not. Tables whose
    columns or schema differ from the code are not written. ``fresh_pending``
    does not hold writes: the worker makes the table on its next tick.
    """
    if _rebuild_seq(site) and not _rebuild_failed(site):
        return "rebuild"
    kind = check_drift(read(site), current_versions()).kind
    if kind == "columns" or kind == "schema":
        return kind
    return None
