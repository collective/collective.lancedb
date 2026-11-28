"""The vector cache: vectors of chunk texts, made ahead and looked up.

A cache table maps the sha256 of a chunk's text to the vector of that
text, for one fingerprint: the model, its revision and the way the vectors
are made. Before the worker gives the texts of a tick to the model, it
looks them up there; a text that is found is not embedded again.

Only explicit steps put rows into a cache table: ``build`` (embed the
texts of a copy of a LanceDB directory) and ``import_file``. The worker's
own embeddings are never added. The steps live in ``cache_tools``.

Before the vectors of a table are used, the worker checks a sample of
them against the model: ``SAMPLE_SIZE`` hits that agree, at most
``SAMPLE_PER_DOCUMENT`` from one document. Until then every hit is
embedded again and the model's vector is written. A row that is not a
vector (a missing or non-numeric value, or one the provider's checks
refuse) is treated as not found: the cache only saves time, the model's
answer is what counts.

This module imports neither Plone nor an embedding library.

    python -m collective.lancedb.vector.cache build|export ...

runs the steps that need no Plone site (see ``cache_tools``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import weakref
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from ZODB.POSException import ConflictError

from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.schema import cache_table_name
from collective.lancedb.embedding.interfaces import Vector
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.provider import NORMALIZATION
from collective.lancedb.embedding.provider import EmbeddingDimensionMismatch
from collective.lancedb.embedding.provider import EmbeddingNotNormalizable
from collective.lancedb.embedding.provider import finish_vector

logger = logging.getLogger(__name__)

FORMAT = "vector-cache-1"

#: Hits compared with the model before a table is used, and how many of
#: them one document may give (the chunks of one document are alike).
SAMPLE_SIZE = 16
SAMPLE_PER_DOCUMENT = 2
#: The largest cosine distance between a cached vector and the model's own
#: vector of the same text that is taken as the same vector. In a synthetic
#: run the vectors of one model on a GPU and on the CPU differed by less
#: than 2e-7, and different texts were more than 0.02 apart.
SAMPLE_TOLERANCE = 1e-4
#: Failed lookups in a row after which this process stops looking up (the
#: cache is then refused with the reason ``UNREADABLE``). A provisional
#: number: one failure may be a passing error of the disk.
FAILURES_BEFORE_UNREADABLE = 3

#: States of a cache in this process (``CacheUse.state``); None until the
#: worker first looked for the table.
ABSENT = "absent"
CHECKING = "checking"
ACTIVE = "active"
REFUSED = "refused"
IGNORED = "ignored"
#: Reasons a table is not used (``CacheUse.reason``); the state is then
#: always ``REFUSED``.
UNREADABLE = "unreadable"
FINGERPRINT_MISMATCH = "fingerprint_mismatch"
REVISION_UNKNOWN = "revision_unknown"
SAMPLE_MISMATCH = "sample_mismatch"

#: Fields of the fingerprint that only record how the vectors were made;
#: they are neither compared nor part of the table name.
RECORD_ONLY = ("provider", "onnxruntime", "fastembed", "package_version", "rows")

_BAD_VECTOR = (EmbeddingDimensionMismatch, EmbeddingNotNormalizable)


def text_key(text: str) -> str:
    """The key of a chunk's text: the sha256 of the text exactly as it is
    handed to the provider, before the provider adds its prefix, as UTF-8.
    No other normalization: any change to the text is another key."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint_of(spec: ModelSpec, revision: str | None) -> dict[str, Any] | None:
    """What decides the vector of a text, for ``spec`` at ``revision``;
    None when the revision is not known (nothing may be cached then)."""
    if not revision:
        return None
    return {
        "format": FORMAT,
        "model_id": spec.model_id,
        "dimension": spec.dimension,
        "max_tokens": spec.max_tokens,
        "pooling": spec.pooling,
        "passage_prefix": spec.passage_prefix,
        "model_file": spec.model_file,
        "normalization": NORMALIZATION,
        "revision": revision,
    }


def compared(fingerprint: Mapping[str, Any]) -> dict[str, Any]:
    return {
        name: value for name, value in fingerprint.items() if name not in RECORD_ONLY
    }


def fingerprint_hash(fingerprint: Mapping[str, Any]) -> str:
    text = json.dumps(compared(fingerprint), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def table_for(fingerprint: Mapping[str, Any]) -> TableName:
    return cache_table_name(fingerprint_hash(fingerprint))


def encode_fingerprint(fingerprint: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(fingerprint), sort_keys=True).encode("utf-8")


def decode_fingerprint(raw: bytes | None) -> dict[str, Any] | None:
    """The fingerprint stored with a table or a file; None when there is
    none or it cannot be read."""
    if not raw:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("format") != FORMAT:
        return None
    return value


def cache_vector(raw: object, dimension: int) -> list[float] | None:
    """A cached vector checked and normalized as the provider does with
    the model's; None when it is not one (an empty value, a missing or non
    numeric element, another length, no direction)."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None
    if any(
        isinstance(value, bool) or not isinstance(value, int | float) for value in raw
    ):
        return None
    try:
        return finish_vector(raw, dimension=dimension)
    except _BAD_VECTOR:
        return None


def table_mismatch(
    backend: LanceBackend, table: TableName, fingerprint: Mapping[str, Any]
) -> str | None:
    """None when ``table`` holds vectors of ``fingerprint``; otherwise why
    not: ``UNREADABLE`` (no readable fingerprint, or vectors of another
    width) or ``FINGERPRINT_MISMATCH``. The worker, a build and an import
    ask the same before they use a table that is already there."""
    stored = decode_fingerprint(backend.cache_metadata(table))
    if stored is None or backend.cache_dimension(table) != fingerprint["dimension"]:
        return UNREADABLE
    if compared(stored) != compared(fingerprint):
        return FINGERPRINT_MISMATCH
    return None


def cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    """1 - the cosine of two vectors that are already of length 1."""
    return 1.0 - math.fsum(a * b for a, b in zip(left, right, strict=True))


@dataclass
class _Sample:
    holder: Any
    position: int
    cached: list[float]
    #: The document it was taken from (site and uid).
    document: Any


@dataclass
class CacheUse:
    """The cache of one model in this process: whether its table is used,
    and the numbers the status page shows (since the process started)."""

    spec: ModelSpec
    state: str | None = None
    reason: str | None = None
    table: TableName | None = None
    fingerprint: dict[str, Any] | None = None
    rows: int | None = None
    #: Hits whose vector was handed to the tick (a document the tick did
    #: not get to in its time is counted too).
    used: int = 0
    #: Hits embedded again while the sample was being checked.
    checked: int = 0
    #: Texts the table did not have.
    missed: int = 0
    #: Hits that were not a vector (embedded instead).
    rejected: int = 0
    _samples_passed: int = 0
    _pending: list[_Sample] = field(default_factory=list)
    #: Hits of the sample that were compared and agreed, by document,
    #: across ticks: at most ``SAMPLE_PER_DOCUMENT`` from one document,
    #: however often it comes. Hits taken but not compared (the model made
    #: no vector for them) are not counted: they stay in ``_pending`` for
    #: their tick only.
    _sampled: dict[Any, int] = field(default_factory=dict)
    _failures: int = 0
    _warned: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # -- finding the table --------------------------------------------------------

    def resolve(self, backend: LanceBackend, revision: str | None) -> None:
        """Find this model's table, once per process."""
        with self._lock:
            if self.state is not None:
                return
            fingerprint = fingerprint_of(self.spec, revision)
            if fingerprint is None:
                self._stop(REVISION_UNKNOWN)
                return
            self.fingerprint = fingerprint
            self.table = table_for(fingerprint)
            try:
                if not backend.table_exists(self.table):
                    self.state = ABSENT
                    return
                mismatch = table_mismatch(backend, self.table, fingerprint)
                self.rows = backend.count_rows(self.table)
            except ConflictError:
                raise
            except Exception:
                self._stop(UNREADABLE)
                return
            if mismatch is not None:
                self._stop(mismatch)
            else:
                self.state = CHECKING

    def _stop(self, reason: str) -> None:
        # Whatever the reason, the table is not looked up again in this
        # process: a new process looks for it afresh.
        self.state = REFUSED
        self.reason = reason
        self._sampled.clear()
        logger.warning("the vector cache is not used: %s", reason)
        self.log_counts("refused")

    def log_counts(self, when: str) -> None:
        """One log line of this process's counts: they start again at 0
        with the next process, and the log keeps them."""
        logger.info(
            "vector cache of %s, %s: state=%s used=%d checked=%d missed=%d rejected=%d",
            self.spec.model_id,
            when,
            self.state,
            self.used,
            self.checked,
            self.missed,
            self.rejected,
        )

    @property
    def looks_up(self) -> bool:
        return self.state in (CHECKING, ACTIVE)

    # -- the tick's lookup ---------------------------------------------------------

    def known(
        self,
        backend: LanceBackend,
        holders: Sequence[Any],
        texts: Sequence[Sequence[str]],
        documents: Sequence[Any] | None = None,
        skip: Sequence[Collection[int]] | None = None,
    ) -> list[dict[int, Vector]]:
        """For each document (``holders[i]`` with ``texts[i]``), the vectors
        to use by position. While the sample is checked, nothing is used:
        some hits are kept to compare with the model (``settle``).
        ``documents[i]`` names the document (its site and uid) for counting
        the sample by document; without it each holder counts on its own.
        Positions in ``skip[i]`` already have their vector: they are not
        looked up, counted or sampled, and the other positions keep their
        place (a sample is compared at its own position)."""
        empty: list[dict[int, Vector]] = [{} for _ in texts]
        skipped: list[Collection[int]] = (
            list(skip) if skip is not None else [() for _ in texts]
        )
        with self._lock:
            # Hits taken in an earlier tick that never reached ``settle``
            # (the tick raised) are dropped, not counted.
            self._pending = []
            if not self.looks_up or self.table is None:
                return empty
            keys = sorted(
                {
                    text_key(text)
                    for group, passed in zip(texts, skipped, strict=True)
                    for position, text in enumerate(group)
                    if position not in passed
                }
            )
            if not keys:
                return empty
            try:
                found = backend.lookup_cache(self.table, keys)
            except ConflictError:
                raise
            except Exception:
                self._failures += 1
                if self._failures >= FAILURES_BEFORE_UNREADABLE:
                    self._stop(UNREADABLE)
                return empty
            self._failures = 0
            dimension = self.spec.dimension
            result = []
            names = (
                list(documents) if documents is not None else [id(h) for h in holders]
            )
            for holder, group, name, passed in zip(
                holders, texts, names, skipped, strict=True
            ):
                usable: dict[int, Vector] = {}
                for position, text in enumerate(group):
                    if position in passed:
                        continue
                    raw = found.get(text_key(text))
                    if raw is None:
                        self.missed += 1
                        continue
                    vector = cache_vector(raw, dimension)
                    if vector is None:
                        self.rejected += 1
                        continue
                    if self.state == ACTIVE:
                        usable[position] = vector
                        self.used += 1
                        continue
                    self.checked += 1
                    wanted = SAMPLE_SIZE - self._samples_passed - len(self._pending)
                    taken = self._sampled.get(name, 0) + sum(
                        1 for sample in self._pending if sample.document == name
                    )
                    if taken < SAMPLE_PER_DOCUMENT and wanted > 0:
                        self._pending.append(_Sample(holder, position, vector, name))
                result.append(usable)
            if self.rejected and not self._warned:
                self._warned = True
                logger.warning(
                    "the vector cache has had %d rows that are not vectors; "
                    "those texts were embedded",
                    self.rejected,
                )
            return result

    def settle(self, vectors_of: Any) -> None:
        """Compare the kept hits with the model's vectors of the same texts.

        ``vectors_of(holder)`` gives the vectors the model made for that
        document, or None when it made none (the document failed).
        """
        with self._lock:
            pending, self._pending = self._pending, []
            if self.state != CHECKING:
                return
            for sample in pending:
                vectors = vectors_of(sample.holder)
                if vectors is None or vectors[sample.position] is None:
                    # Not compared (the document failed, or was not begun):
                    # its place goes back.
                    continue
                model = [float(value) for value in vectors[sample.position]]
                if cosine_distance(model, sample.cached) > SAMPLE_TOLERANCE:
                    self._stop(SAMPLE_MISMATCH)
                    return
                self._samples_passed += 1
                self._sampled[sample.document] = (
                    self._sampled.get(sample.document, 0) + 1
                )
            if self._samples_passed >= SAMPLE_SIZE:
                self.state = ACTIVE
                self._sampled.clear()
                self.log_counts("active")

    def shown(self) -> dict[str, Any]:
        """What the status page shows of this cache."""
        with self._lock:
            return {
                "state": self.state or ABSENT,
                "reason": self.reason,
                "rows": self.rows,
                "fingerprint": None
                if self.fingerprint is None
                else fingerprint_hash(self.fingerprint),
                "used": self.used,
                "checked": self.checked,
                "missed": self.missed,
                "rejected": self.rejected,
            }


#: The caches of this process, per backend (a backend opened again, or
#: another directory, finds its tables afresh) and model.
_uses: weakref.WeakKeyDictionary[Any, dict[str, CacheUse]] = weakref.WeakKeyDictionary()
_uses_lock = threading.Lock()


def cache_use(backend: LanceBackend, spec: ModelSpec) -> CacheUse:
    """The cache of ``spec``'s model on ``backend`` in this process."""
    with _uses_lock:
        by_model = _uses.setdefault(backend, {})
        use = by_model.get(spec.model_id)
        if use is None or use.spec != spec:
            use = by_model[spec.model_id] = CacheUse(spec)
        return use


def peek_cache_use(backend: LanceBackend | None, model_id: str) -> CacheUse | None:
    if backend is None:
        return None
    with _uses_lock:
        return _uses.get(backend, {}).get(model_id)


def log_cache_counts() -> None:
    """A log line for each cache table this process found, as it stops
    (none for a site without one).

    Never waits: a worker thread that did not stop in time may still hold
    a lock, and the process must stop all the same. A cache whose counts
    cannot be read at once gets a line that says so.
    """
    if not _uses_lock.acquire(blocking=False):
        logger.info("vector cache counts not read as the process stops: in use")
        return
    try:
        uses = [use for by_model in _uses.values() for use in by_model.values()]
    finally:
        _uses_lock.release()
    for use in uses:
        if not use._lock.acquire(blocking=False):
            logger.info(
                "vector cache of %s, process stopping: counts not read (in use)",
                use.spec.model_id,
            )
            continue
        try:
            if use.state not in (None, ABSENT):
                use.log_counts("process stopping")
        finally:
            use._lock.release()


def forget_cache_uses() -> None:
    """Forget every cache of this process: the next tick looks for the
    tables again."""
    with _uses_lock:
        _uses.clear()


if __name__ == "__main__":  # pragma: no cover - the command line
    import sys

    from collective.lancedb.vector.cache_tools import main

    sys.exit(main(sys.argv[1:]))
