"""Keep the chunks table in step with the documents table.

Two things happen on the worker's side. Right after a batch of documents
was written, ``after_apply_changes`` notes what that means for the chunks:
a written body is to be embedded, a deleted document loses its chunks, a
changed ACL is copied to its chunks. Later, outside that write,
``run_tick`` embeds: first the pending documents, then, while the table
is being built, the documents the scan of the documents table reaches.

Noting the changes needs no model, so it goes on while vector search is
turned off, not installed or without a thread count; only the embedding
waits.
"""

from __future__ import annotations

import logging
import os
import threading
import weakref
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import AbstractContextManager
from contextlib import nullcontext
from dataclasses import dataclass
from dataclasses import field
from itertools import islice
from typing import Any
from typing import Protocol

from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import WriteStopped
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import ChunkKey
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import RowKey
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.config import ConfigurationError
from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.interfaces import Vector
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import BATCH_SIZE
from collective.lancedb.embedding.provider import embedding_threads
from collective.lancedb.embedding.provider import fastembed_available
from collective.lancedb.embedding.provider import resolve_spec
from collective.lancedb.embedding.provider import shared_provider
from collective.lancedb.vector.availability import ABSENT
from collective.lancedb.vector.availability import BUILDING
from collective.lancedb.vector.availability import embed_blocker
from collective.lancedb.vector.cache import CacheUse
from collective.lancedb.vector.cache import cache_use
from collective.lancedb.vector.cache import cache_vector
from collective.lancedb.vector.chunker import MAX_CHUNKS_PER_DOCUMENT
from collective.lancedb.vector.chunker import split
from collective.lancedb.vector.reuse import embedding_key
from collective.lancedb.vector.reuse import key_fingerprint
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import state_of

logger = logging.getLogger(__name__)

#: Documents embedded in one tick.
DOCS_PER_TICK = 8
#: Chunks embedded in one tick, from the second document on: the first
#: document is taken whole, whatever its size.
CHUNKS_PER_TICK = 64
#: Rows of the documents table the scan reads in one tick (stopped by
#: the backend).
CURSOR_SCAN = 500
#: Rows of the chunks table the scan reads in one tick (stopped by the
#: backend).
CHUNK_KEY_ROWS = 4_000
#: Documents that are gone whose chunks one tick removes at most (one write).
ORPHANS_PER_TICK = 500
#: Rows one tick reads at most when looking for such chunks.
ORPHAN_ROWS = 10_000
#: After this many seconds no further document is started in a tick.
MAX_TICK_SECONDS = 5.0
#: Attempts before a document is given up.
MAX_ATTEMPTS = 5

#: Where an attempt failed. Decided by the step, not by the exception:
#: the model and the table raise the same types.
CHUNKING_FAILED = "chunking_failed"
EMBEDDING_FAILED = "embedding_failed"
CHUNK_WRITE_FAILED = "chunk_write_failed"
STAGES = (CHUNKING_FAILED, EMBEDDING_FAILED, CHUNK_WRITE_FAILED)


@dataclass(frozen=True)
class VectorizeReport:
    """What one tick of embedding did."""

    #: Documents dealt with: embedded, or gone and their chunks removed.
    done: int
    #: Documents whose chunks were up to date: nothing was embedded.
    skipped: int
    #: uid -> the step that failed (one of ``STAGES``).
    failed: Mapping[str, str]
    #: Why nothing could be embedded; None when it could.
    unavailable: str | None
    #: The building scan moved, also when it only skipped documents.
    cursor_moved: bool = False
    #: The state changed (absent to building, building to ready, or a
    #: rescan started).
    state_changed: bool = False
    #: Rows written to or removed from the chunks table: {table: rows}.
    written: Mapping[TableName, int] = field(default_factory=dict)
    #: The result (ok, detail) of the second step of a rebuild, when this
    #: tick ran it or found it waiting; None otherwise. For whoever records
    #: the results of requests: the tick writes none itself.
    rebuild_step: tuple[bool, str] | None = None
    #: Chunk vectors taken from the documents' own rows instead of the
    #: model or the cache.
    reused: int = 0

    @property
    def progressed(self) -> bool:
        """Whether the worker should go on without waiting.

        Never while embedding is unavailable, whatever else the tick did:
        the worker would loop without getting anywhere. Failures alone are
        not progress either; they end after ``MAX_ATTEMPTS``.
        """
        if self.unavailable is not None:
            return False
        return self.done + self.skipped > 0 or self.cursor_moved or self.state_changed


def after_apply_changes(
    state: VectorState,
    backend: LanceBackend,
    chunks: TableName,
    batch: WriteBatch,
    result: BatchResult,
) -> Mapping[TableName, int]:
    """Note what a written batch of documents means for the chunks.

    Returns the rows it wrote to the chunks table (removed, or given new
    filters), by table; empty when it wrote none. The caller counts them
    towards the upkeep of that table once the transaction is committed.

    Called in the transaction of the write, after the documents table took
    the batch. A site that never had vector search is left alone.

    A failing write to the chunks table does not fail the keyword write it
    comes with: it is counted and a comparison of all chunks is asked for.
    A ``ConflictError`` is never caught. Rows written before the failure
    are still returned.
    """
    if state.state == ABSENT:
        return {}
    written = {
        uid for uid, outcome in result.outcomes.items() if outcome is Outcome.WRITTEN
    }
    for record in batch.upserts:
        if record.uid in written:
            # Whether it can be embedded now does not matter: a body that is
            # not noted here would look embedded after the next ACL update.
            state.add_pending(record.uid)
    removed: list[str] = []
    for tombstone in batch.deletes:
        if tombstone.uid in written:
            state.drop(tombstone.uid)
            removed.append(tombstone.uid)
    updates: list[FilterUpdate] = []
    for update in batch.filter_updates:
        if update.uid not in written:
            continue
        if state.is_unreflected(update.uid):
            # Its chunks are vectors of an older body. They get neither the
            # new ACL nor keep the old one: they go, and come back with the
            # document's filters when its body is embedded.
            removed.append(update.uid)
            state.chunks_removed(update.uid)
        else:
            updates.append(update)
    if state.reset_pending:
        # The table is about to be emptied.
        return {}
    rows = 0
    failed = _REMOVAL_FAILED
    try:
        if removed:
            rows += backend.delete_chunks(chunks, removed)
        failed = _UPDATE_FAILED
        if updates:
            rows += backend.update_chunk_filters(chunks, updates)
    except ConflictError:
        raise
    except Exception as exc:
        # The type only: a message may carry paths or text.
        logger.warning(failed, type(exc).__name__)
        state.chunk_write_failed(type(exc).__name__)
    return {chunks: rows} if rows else {}


_REMOVAL_FAILED = (
    "vectors could not be removed after a keyword write (%s); "
    "every document is compared with its vectors again"
)
_UPDATE_FAILED = (
    "permissions of vectors could not be updated after a keyword write (%s); "
    "every document is compared with its vectors again"
)


# -- the embedding tick ---------------------------------------------------------


class TickProvider(Protocol):
    """The model as the tick uses it: an embedding provider that also counts
    tokens, and that may not be loaded yet."""

    def state(self) -> str: ...

    def start_preload(self) -> bool: ...

    def embed_passages(self, texts: Sequence[str]) -> list[Vector]: ...

    def passage_budget(self) -> int: ...

    def offsets(self, text: str) -> list[tuple[int, int]]: ...

    def count(self, text: str) -> int: ...


class KeepAliveLike(Protocol):
    def may_continue(self) -> bool: ...


class _NoKeepAlive:
    def may_continue(self) -> bool:
        return True


@dataclass(frozen=True)
class TickContext:
    """What one tick needs to know about its site."""

    state: VectorState
    site_id: str
    #: The documents table in use now.
    documents: TableName
    chunks: TableName
    #: Writes to the site's tables are held (a rebuild is switching).
    writes_held: bool
    #: Why this process may not embed (``embed_blocker``); None when it may.
    blocker: str | None
    #: The contract of the configured model; None when the model is unknown.
    contract: EmbeddingContract | None
    #: The epoch of the documents table.
    epoch: int | None
    provider: TickProvider | None
    #: The vector cache of the model (tests give one); otherwise the tick
    #: takes this process's cache of ``cache_spec``'s model on its backend.
    cache: CacheUse | None = None
    cache_spec: ModelSpec | None = None


@dataclass
class _Document:
    record: DocumentRecord
    #: Taken whatever the chunk and time limits say.
    must: bool
    #: Found by the building scan (not from the pending set).
    from_cursor: bool
    spans: list[tuple[int, int]] = field(default_factory=list)
    truncated: bool = False
    #: Found by the scan without any chunk: cut into none, it is an empty
    #: body and there is nothing to write.
    no_chunks: bool = False
    #: By position; a position is None until the model or the cache gave
    #: its vector.
    vectors: list[Vector | None] | None = None
    #: By position, the key of each chunk (``vector.reuse``); None when no
    #: key is known.
    keys: list[str] | None = None
    #: Embedded whole by the model after a failed call: none of its vectors
    #: was used again.
    whole: bool = False

    @property
    def uid(self) -> str:
        return self.record.uid

    def texts(self) -> list[str]:
        return [self.record.body[start:end] for start, end in self.spans]


class _HasEpoch(Protocol):
    epoch: int


def epoch_of(writer_state: _HasEpoch | None) -> int | None:
    """The epoch a tick compares, from the site's writer state.

    The writer raises it when the documents table goes back to older rows;
    ``run_tick`` then compares every chunk with the documents again. None
    for a site without a writer state.
    """
    return None if writer_state is None else int(writer_state.epoch)


#: The generation given for a document whose row is gone; any value will
#: do, the chunks are removed.
_NO_GENERATION = "0" * 16


def run_tick(
    context: TickContext,
    backend: LanceBackend,
    *,
    clock: Callable[[], float],
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[KeepAliveLike]],
) -> VectorizeReport:
    """Embed a tick's worth of documents and write their chunks.

    Called after the worker committed its keyword writes, in a transaction
    of its own. Nothing is written to the chunks table unless the lease is
    still held after the embedding.
    """
    state = context.state
    if context.writes_held or state.reset_pending:
        return _report()
    if context.blocker is not None:
        return _report(unavailable=context.blocker)
    if context.contract is None or context.provider is None:
        return _report(unavailable=reasons.EMBEDDING_UNAVAILABLE)
    provider = context.provider

    changed = False
    if state.state != ABSENT and state.contract != context.contract:
        # Vectors of two models are never mixed in one table: nothing is
        # embedded until the table is rebuilt.
        return _report(unavailable=reasons.MODEL_MISMATCH)
    try:
        keyed = _key_column(
            context, backend, context.contract.dimension, lease_ok, keepalive
        )
    except SchemaMismatch as exc:
        # Not raised: the tick runs in the transaction that also records
        # the documents table's columns, which must not be lost with it.
        # The work stays pending, and the next tick looks at the table again.
        return _report(unavailable=reasons.reason_for_error(exc))
    if keyed is None:
        # The lease was lost: nothing is begun; another writer looks again.
        return _report()
    if state.state == ABSENT:
        backend.ensure_chunks_table(context.chunks, context.contract.dimension)
        state.start_building(context.contract, epoch=context.epoch)
        changed = True
    state.see_epoch(context.epoch)
    changed = state.restart_if_missed() or changed

    if provider.state() != "loaded":
        # Loading may take long, and may download: it happens in the
        # background, and this tick does not wait for it.
        provider.start_preload()
        return _report(unavailable=reasons.EMBEDDING_UNAVAILABLE, state_changed=changed)

    cache = context.cache
    if cache is None and context.cache_spec is not None:
        cache = cache_use(backend, context.cache_spec)
    if cache is not None:
        cache.resolve(backend, _revision_of(provider))
    started = clock()
    failed: dict[str, str] = {}
    documents, gone = _pending_documents(context, backend)
    scan = _Scan.read(context, backend) if state.scanning else None
    if scan is not None:
        documents.extend(scan.documents(context, backend))
        _note_cuts(context, backend, scan.at_limit, provider)
    taken = _select(_chunked(documents, provider, state, failed))
    fingerprint = None
    if keyed:
        spec = context.cache_spec if cache is None else cache.spec
        fingerprint = key_fingerprint(spec, _revision_of(provider))
        _say_complete(context, backend, _revision_of(provider), fingerprint)
    previous = _previous_vectors(
        context, backend, taken, fingerprint, context.contract.dimension
    )

    written = 0
    done = 0
    embedded: list[_Document] = []
    # The lease is kept alive only while there is something to embed or
    # to write.
    orphans = scan.orphans[:ORPHANS_PER_TICK] if scan is not None else []
    #: The cursor does not pass a stretch in which chunks without a document
    #: were found: the bounded read may not have shown all of them. The next
    #: tick reads it again, and moves on when it finds none.
    held = bool(orphans)
    with (
        keepalive() if taken or gone or orphans else nullcontext(_NoKeepAlive())
    ) as keep:
        embedded = _embed(
            taken, provider, clock, started, failed, cache, backend, previous
        )
        complete = {id(document) for document in embedded if not document.whole}
        reused = sum(
            len(found)
            for document, found in zip(taken, previous, strict=True)
            if id(document) in complete
        )
        # A document found without chunks that is cut into none is an
        # empty body: done, with nothing to write.
        sets = [
            _chunk_set(document)
            for document in embedded
            if document.spans or not document.no_chunks
        ]
        sets.extend(ChunkSet(uid, _NO_GENERATION, ()) for uid in gone)
        if sets:
            if not (keep.may_continue() and lease_ok()):
                # The lease may be another process's by now. What was
                # embedded is dropped; the documents stay pending.
                return _report(failed=failed, state_changed=changed)
            stale, rows, unwritten = _write(context, backend, sets)
            written += rows
            for uid in unwritten:
                failed[uid] = CHUNK_WRITE_FAILED
            for uid in gone:
                if uid not in unwritten:
                    state.drop(uid)
                    done += 1
            for document in embedded:
                if document.uid in unwritten or document.uid in stale:
                    # A stale set: the document was written again meanwhile
                    # and is pending for its new body.
                    continue
                state.embedded(
                    document.uid,
                    truncated=document.truncated,
                    body_version=document.record.body_version,
                )
                if document.truncated:
                    # For the operator to find which document it was: the uid
                    # only, never the text.
                    logger.info(
                        "document %s was cut at %d chunks; the remaining text "
                        "was not embedded",
                        document.uid,
                        MAX_CHUNKS_PER_DOCUMENT,
                    )
                done += 1
        if orphans and keep.may_continue() and lease_ok():
            try:
                written += backend.delete_chunks(context.chunks, orphans)
            except ConflictError:
                raise
            except Exception as exc:
                # Tried again with the next tick, from the same cursor.
                state.count_failure(type(exc).__name__)
            else:
                for uid in orphans:
                    state.drop(uid)
                done += len(orphans)
    numbers = {
        document.uid: (document.record.body_version, document.record.body_contract)
        for document in documents
    }
    for uid, stage in failed.items():
        state.note_failure(
            uid, stage, limit=MAX_ATTEMPTS, numbers=numbers.get(uid, (None, None))
        )

    skipped = 0
    moved = False
    if scan is not None and not held:
        resolved = {document.uid for document in embedded} | set(failed)
        skipped, moved, finished = scan.advance(state, resolved)
        if finished:
            state.finish_building()
            changed = True
    if reused:
        # Tells the vectors this process did not have to make (the cache
        # counts its own) from the model's work.
        logger.info(
            "site %s: %d chunk vectors were taken from the documents' own rows",
            context.site_id,
            reused,
        )
    return _report(
        done=done,
        skipped=skipped,
        failed=failed,
        cursor_moved=moved,
        state_changed=changed,
        written={context.chunks: written} if written else {},
        reused=reused,
    )


def _report(
    *,
    done: int = 0,
    skipped: int = 0,
    failed: Mapping[str, str] | None = None,
    unavailable: str | None = None,
    cursor_moved: bool = False,
    state_changed: bool = False,
    written: Mapping[TableName, int] | None = None,
    rebuild_step: tuple[bool, str] | None = None,
    reused: int = 0,
) -> VectorizeReport:
    return VectorizeReport(
        done=done,
        skipped=skipped,
        failed=dict(failed or {}),
        unavailable=unavailable,
        cursor_moved=cursor_moved,
        state_changed=state_changed,
        written=dict(written or {}),
        rebuild_step=rebuild_step,
        reused=reused,
    )


def _pending_documents(
    context: TickContext, backend: LanceBackend
) -> tuple[list[_Document], list[str]]:
    """The first pending documents with their bodies, and the pending uids
    whose row is gone."""
    uids = list(islice(context.state.pending.keys(), DOCS_PER_TICK))
    if not uids:
        return [], []
    records = backend.read_records(
        context.documents, context.site_id, uids=uids, limit=len(uids)
    )
    found = {record.uid: record for record in records}
    documents = [
        _Document(found[uid], must=False, from_cursor=False)
        for uid in uids
        if uid in found
    ]
    if documents:
        documents[0].must = True
    return documents, [uid for uid in uids if uid not in found]


@dataclass
class _Scan:
    """One tick's look at the documents after the building cursor."""

    #: (uid, generation) of the documents after the cursor, in uid order.
    keys: list[tuple[str, str]]
    #: Those whose chunks are of another generation, or missing.
    candidates: list[str]
    #: Those that were pending or failed: left to the pending set.
    passed: set[str]
    #: Whether the scan read to the end of the table.
    complete: bool
    #: uids with chunks in the stretch read whose document is gone, in
    #: order; maybe not all of them.
    orphans: list[str]

    #: Candidates without any chunk.
    without_chunks: set[str]
    #: Documents whose whole chunks reach the chunk limit and that are not
    #: kept as cut: cut or exactly that long, which only their body tells.
    at_limit: list[str] = field(default_factory=list)

    @classmethod
    def read(cls, context: TickContext, backend: LanceBackend) -> _Scan:
        state = context.state
        page = backend.scan_document_keys(
            context.documents,
            context.site_id,
            after_uid=state.cursor_uid or None,
            limit=CURSOR_SCAN,
        )
        grouped: dict[str, list[RowKey]] = {}
        for key in page.rows:
            grouped.setdefault(key.uid, []).append(key)
        order = list(grouped)
        end: str | None = None
        alone = False
        if page.cut and order:
            # The last uid may have rows the read did not reach: the next
            # tick reads it again, whole. Unless it filled the read alone.
            order, end, alone = _stop_before(order, order[-1])
        # A uid with several rows is not judged here (which of them counts
        # is for the read with the body to tell), nor one that filled a
        # read alone: they wait to be embedded.
        unsure = {uid for uid in order if len(grouped[uid]) > 1}
        if alone:
            unsure.update(order)
        single = {
            uid: grouped[uid][0]
            for uid in order
            if uid not in unsure and not grouped[uid][0].is_deleted
        }
        judged = [uid for uid in order if uid in single]
        chunks: dict[str, list[ChunkKey]] = {}
        if judged:
            found = backend.chunk_keys(context.chunks, judged, limit=CHUNK_KEY_ROWS)
            for chunk in found.rows:
                chunks.setdefault(chunk.uid, []).append(chunk)
            if found.cut and found.rows:
                # Likewise for the last uid whose chunks were reached.
                order, end, alone = _stop_before(order, found.rows[-1].uid)
                if alone:
                    unsure.update(order)
                    single.pop(end, None)
                single = {uid: row for uid, row in single.items() if uid in order}
        complete = end is None
        for uid in order:
            if uid in unsure and not state.is_unreflected(uid):
                state.add_pending(uid)
        # A failed uid whose row is now another body (a table taken back,
        # then forward again: no write, so no hook) is pending again, with
        # a fresh count; one whose row is the same stays given up. This
        # does not depend on whether its chunks could be judged.
        for uid, now in _present_inputs(context, backend, grouped, order).items():
            if now != state.failed_numbers(uid):
                state.add_pending(uid)
        present = [uid for uid in order if uid in unsure or uid in single]
        # The chunks in the same stretch of uids that belong to none of the
        # documents read: their document is gone (a failed removal, a table
        # that was taken back), and nothing else would ever look at them.
        # The read is bounded; what it did not reach is found by the next
        # tick, which reads the same stretch again.
        orphans = backend.chunk_uids_between(
            context.chunks,
            after_uid=state.cursor_uid or None,
            through_uid=None if complete else (order[-1] if order else None),
            without=present,
            limit=ORPHAN_ROWS,
        )
        # A pending or failed uid is not judged by its chunks: an ACL
        # update moves the generation of chunks that stand for an old body.
        # Such a uid is passed over; the pending set, a retry or its next
        # edit takes care of it.
        passed = {uid for uid in order if state.is_unreflected(uid)}
        # The others are embedded again when their chunks do not form the
        # whole set of their row (body version, contract, generation).
        candidates = [
            uid
            for uid in order
            if uid in single
            and uid not in passed
            and not _whole(single[uid], chunks.get(uid, []))
        ]
        keys = [
            (
                uid,
                single[uid].generation if uid in single else grouped[uid][0].generation,
            )
            for uid in order
        ]
        without_chunks = {uid for uid in candidates if uid not in chunks}
        at_limit = _check_cuts(state, order, single, chunks, candidates, passed)
        # A uid kept as cut in this stretch without a document read: its
        # document is gone (the removal of its chunks was committed in
        # LanceDB, and the transaction that noted it was lost).
        through = None if complete else (order[-1] if order else None)
        if order or complete:
            for uid in state.truncated_between(state.cursor_uid, through):
                if uid not in present:
                    state.chunks_removed(uid)
        return cls(
            keys, candidates, passed, complete, orphans, without_chunks, at_limit
        )

    def documents(self, context: TickContext, backend: LanceBackend) -> list[_Document]:
        uids = self.candidates[:DOCS_PER_TICK]
        if not uids:
            return []
        records = backend.read_records(
            context.documents, context.site_id, uids=uids, limit=len(uids)
        )
        found = [
            _Document(
                record,
                must=False,
                from_cursor=True,
                no_chunks=record.uid in self.without_chunks,
            )
            for record in records
        ]
        if found:
            # So that the scan moves on however much is pending.
            found[0].must = True
        return found

    def advance(self, state: VectorState, resolved: set[str]) -> tuple[int, bool, bool]:
        """Move the cursor past everything dealt with: (documents skipped as
        up to date, whether the cursor moved, whether the scan is over)."""
        waiting = [uid for uid in self.candidates if uid not in resolved]
        stop = waiting[0] if waiting else None
        embedding = set(self.candidates) | self.passed
        skipped = 0
        cursor = state.cursor_uid
        for uid, _ in self.keys:
            if uid == stop:
                break
            if uid not in embedding:
                skipped += 1
            cursor = uid
        moved = cursor != state.cursor_uid
        state.cursor_uid = cursor
        return skipped, moved, stop is None and self.complete


def _chunked(
    documents: list[_Document],
    provider: TickProvider,
    state: VectorState,
    failed: dict[str, str],
) -> list[_Document]:
    """Split the bodies; a document that cannot be split is a failure."""
    chunked = []
    for document in documents:
        try:
            chunks, document.truncated = split(document.record.body, provider)
        except ConflictError:
            raise
        except Exception:
            failed[document.uid] = CHUNKING_FAILED
            continue
        document.spans = [(chunk.source_start, chunk.source_end) for chunk in chunks]
        chunked.append(document)
    return chunked


def _select(documents: list[_Document]) -> list[_Document]:
    """The documents of this tick.

    The first pending document and the first document of the scan are
    always taken, so that both move on. Others are taken while the tick
    stays within its numbers of documents and chunks; a document is never
    taken in part.
    """
    taken: list[_Document] = []
    total = 0
    for from_cursor in (False, True):
        for document in documents:
            if document.from_cursor is not from_cursor:
                continue
            size = len(document.spans)
            if not document.must and (
                len(taken) >= DOCS_PER_TICK or total + size > CHUNKS_PER_TICK
            ):
                break
            taken.append(document)
            total += size
    return taken


def _embed(
    documents: list[_Document],
    provider: TickProvider,
    clock: Callable[[], float],
    started: float,
    failed: dict[str, str],
    cache: CacheUse | None = None,
    backend: LanceBackend | None = None,
    previous: Sequence[Mapping[int, Vector]] | None = None,
) -> list[_Document]:
    """Embed the chunks, at most ``BATCH_SIZE`` per call to the model.

    Positions in ``previous`` take the vector found in the document's own
    rows; of the others, texts the vector cache has are not given to the
    model. Calls are not aligned with documents. Once the tick is over its
    time, no further document is begun, except those that are always
    taken; a document that was begun is finished. Returns the documents
    that have all their vectors.
    """
    texts = [document.texts() for document in documents]
    own: list[Mapping[int, Vector]] = (
        list(previous) if previous is not None else [{} for _ in documents]
    )
    known: list[dict[int, Vector]] = [{} for _ in documents]
    if cache is not None and backend is not None and cache.looks_up:
        known = cache.known(
            backend,
            documents,
            texts,
            [(document.record.site_id, document.uid) for document in documents],
            skip=[set(found) for found in own],
        )
    known = [{**cached, **found} for cached, found in zip(known, own, strict=True)]
    begun: list[_Document] = []
    broken: set[str] = set()
    buffer: list[tuple[_Document, int, str]] = []
    over = False

    def flush() -> None:
        nonlocal over
        try:
            vectors = provider.embed_passages([text for _, _, text in buffer])
        except ConflictError:
            raise
        except Exception:
            # Which text broke the call is not known: every document in it
            # is tried again on its own.
            broken.update(document.uid for document, _, _ in buffer)
        else:
            for (document, position, _), vector in zip(buffer, vectors, strict=True):
                assert document.vectors is not None
                document.vectors[position] = vector
        buffer.clear()
        over = clock() - started > MAX_TICK_SECONDS

    for document, document_texts, cached in zip(documents, texts, known, strict=True):
        if over and not document.must:
            continue
        slots: list[Vector | None] = [None] * len(document_texts)
        document.vectors = slots
        begun.append(document)
        for position, text in enumerate(document_texts):
            found = cached.get(position)
            if found is not None:
                slots[position] = found
                continue
            buffer.append((document, position, text))
            if len(buffer) == BATCH_SIZE:
                flush()
    if buffer:
        flush()

    complete = []
    for document in begun:
        if document.uid in broken:
            try:
                every = document.texts()
                document.vectors = [
                    vector
                    for start in range(0, len(every), BATCH_SIZE)
                    for vector in provider.embed_passages(
                        every[start : start + BATCH_SIZE]
                    )
                ]
                document.whole = True
            except ConflictError:
                raise
            except Exception:
                failed[document.uid] = EMBEDDING_FAILED
                continue
        complete.append(document)
    if cache is not None:
        done = {id(document) for document in complete}
        cache.settle(lambda holder: holder.vectors if id(holder) in done else None)
    return complete


# -- the documents' own vectors --------------------------------------------------------

#: Per backend and chunks table, whether this process writes and reads the
#: key column: found once, then kept for the life of the process.
_key_columns: weakref.WeakKeyDictionary[Any, dict[TableName, bool]] = (
    weakref.WeakKeyDictionary()
)
_key_columns_lock = threading.Lock()


#: Per backend, the chunks tables this process said were complete.
_said_complete: weakref.WeakKeyDictionary[Any, set[TableName]] = (
    weakref.WeakKeyDictionary()
)


def _say_complete(
    context: TickContext,
    backend: LanceBackend,
    revision: str | None,
    fingerprint: str | None,
) -> None:
    """Log once per process and site that its chunks table has every
    column, seen on the table itself: the operator's sign that the dates
    and keys can be written (a missing table made in this round is seen
    there now, after ``ensure_chunks_table``)."""
    with _key_columns_lock:
        if context.chunks in _said_complete.get(backend, set()):
            return
    shape = backend.chunk_table_shape(context.chunks, context.contract.dimension)  # type: ignore[union-attr]
    if shape != "current":
        return
    _note_key_column(backend, context.chunks, True)
    with _key_columns_lock:
        _said_complete.setdefault(backend, set()).add(context.chunks)
    if fingerprint is None:
        made = "no keys are made: the revision of the model is not known"
    else:
        made = f"keys are made for model revision {revision}"
    logger.info(
        "site %s: the chunks table has the key and date columns; %s",
        context.site_id,
        made,
    )


def _note_key_column(backend: LanceBackend, table: TableName, keyed: bool) -> None:
    with _key_columns_lock:
        _key_columns.setdefault(backend, {})[table] = keyed


def _key_column(
    context: TickContext,
    backend: LanceBackend,
    dimension: int,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[KeepAliveLike]],
) -> bool | None:
    """Whether the chunks table has the key column, which it is given when
    it has the older shape; None when the lease was lost on the way: the
    adding is kept alive like an embedding, and every try of it first asks
    whether the writer may go on.

    The key only saves embedding: a table of the older shape that cannot
    be given the columns is written as before, without keys. A table of
    another shape raises ``SchemaMismatch``, before anything is embedded or
    written, and is not remembered: it is looked at again in every tick.
    """
    with _key_columns_lock:
        found = _key_columns.get(backend, {}).get(context.chunks)
    if found is not None:
        return found
    shape = backend.chunk_table_shape(context.chunks, dimension)
    if shape == "missing":
        # ``ensure_chunks_table`` makes it with the column.
        return True
    if shape == "older":
        if not lease_ok():
            return None
        with keepalive() as keep:

            def may_continue() -> bool:
                return keep.may_continue() and lease_ok()

            try:
                shape = backend.add_chunk_columns(
                    context.chunks, dimension, may_continue=may_continue
                )
            except WriteStopped:
                return None
            except ConflictError:
                raise
            except Exception as exc:
                if not may_continue():
                    return None
                logger.warning(
                    "site %s: the key column could not be added to the chunks "
                    "table (%s); vectors are not used again in this process",
                    context.site_id,
                    type(exc).__name__,
                )
                _note_key_column(backend, context.chunks, False)
                return False
            if not may_continue():
                return None
    if shape != "current":
        logger.warning(
            "site %s: the chunks table has a shape this version does not "
            "write; nothing is embedded until it is rebuilt",
            context.site_id,
        )
        raise SchemaMismatch(f"table {context.chunks} has other columns")
    _note_key_column(backend, context.chunks, True)
    return True


def _previous_vectors(
    context: TickContext,
    backend: LanceBackend,
    documents: list[_Document],
    fingerprint: str | None,
    dimension: int,
) -> list[dict[int, Vector]]:
    """For each document, the vectors by position that its own rows in the
    chunks table hold for the same key; the documents get their keys.

    Without a fingerprint there are no keys and nothing is used again. A
    read that fails uses nothing: the vectors are made as without it.
    """
    empty: list[dict[int, Vector]] = [{} for _ in documents]
    if fingerprint is None or not documents:
        return empty
    for document in documents:
        document.keys = [embedding_key(fingerprint, text) for text in document.texts()]
    try:
        stored = backend.chunk_vectors(
            context.chunks,
            [document.uid for document in documents],
            limit=len(documents) * MAX_CHUNKS_PER_DOCUMENT,
        )
    except ConflictError:
        raise
    except Exception:
        return empty
    found: list[dict[int, Vector]] = []
    for document in documents:
        own = stored.get(document.uid, {})
        vectors: dict[int, Vector] = {}
        assert document.keys is not None
        for position, key in enumerate(document.keys):
            raw = own.get(key)
            if raw is None:
                continue
            vector = cache_vector(raw, dimension)
            if vector is not None:
                vectors[position] = vector
        found.append(vectors)
    return found


def _revision_of(provider: TickProvider) -> str | None:
    """The revision of the loaded model; None when the provider cannot say."""
    revision = getattr(provider, "revision", None)
    if not callable(revision):
        return None
    value = revision()
    return value if isinstance(value, str) and value else None


def _present_inputs(
    context: TickContext,
    backend: LanceBackend,
    grouped: Mapping[str, list[RowKey]],
    order: list[str],
) -> dict[str, tuple[int | None, int | None] | None]:
    """The (body_version, body_contract) of the present row of each failed
    uid in ``order``; None when the document has no live row.

    A uid with one row has it in its keys. Of a uid with several rows the
    keys cannot tell the newest: that row is read, without its body.
    """
    state = context.state
    found: dict[str, tuple[int | None, int | None] | None] = {}
    several = []
    for uid in order:
        if uid not in state.failed:
            continue
        keys = grouped[uid]
        if len(keys) > 1:
            several.append(uid)
        elif keys[0].is_deleted:
            found[uid] = None
        else:
            found[uid] = (keys[0].body_version, keys[0].body_contract)
    if several:
        for record in backend.read_records(
            context.documents,
            context.site_id,
            uids=several,
            limit=len(several),
            with_body=False,
        ):
            found[record.uid] = (record.body_version, record.body_contract)
        for uid in several:
            found.setdefault(uid, None)
    return found


def _check_cuts(
    state: VectorState,
    order: list[str],
    single: dict[str, RowKey],
    chunks: dict[str, list[ChunkKey]],
    candidates: list[str],
    passed: set[str],
) -> list[str]:
    """Bring the uids kept as cut in line with whole chunks the scan found:
    the transaction that noted a write may have been lost after the write
    reached LanceDB. Returns the uids only their body can tell about: whole
    chunks at the limit, unless kept as cut for the same body version."""
    if not state.keeps_truncated:
        return []
    embedding = set(candidates)
    at_limit = []
    for uid in order:
        if uid not in single or uid in passed or uid in embedding:
            continue
        found = chunks.get(uid)
        if not found:
            continue
        total = found[0].chunk_total
        if total is not None and total < MAX_CHUNKS_PER_DOCUMENT:
            state.chunks_removed(uid)
        elif not state.cut_body(uid, found[0].body_version):
            at_limit.append(uid)
    return at_limit


def _note_cuts(
    context: TickContext, backend: LanceBackend, uids: list[str], provider: Any
) -> None:
    """Cut the bodies of ``uids`` as embedding does (the same function,
    tokenizer and limit), without embedding, and keep whether each is cut."""
    if not uids:
        return
    records = backend.read_records(
        context.documents, context.site_id, uids=uids, limit=len(uids)
    )
    for record in records:
        try:
            _chunks, truncated = split(record.body, provider)
        except ConflictError:
            raise
        except Exception:
            # Embedding it would fail the same way; nothing to tell.
            continue
        context.state.note_cut(
            record.uid, truncated=truncated, body_version=record.body_version
        )


def _stop_before(order: list[str], last: str) -> tuple[list[str], str, bool]:
    """The uids of ``order`` before ``last`` and the last of them, or
    ``last`` alone when it is the first (then True: it filled the read)."""
    kept = [uid for uid in order if uid < last]
    if not kept:
        return [last], last, True
    return kept, kept[-1], False


def _whole(row: RowKey, chunks: list[ChunkKey]) -> bool:
    """Whether ``chunks`` are the complete set made from ``row``: of its
    generation, body version and contract number, agreeing on those and on
    ``chunk_total``, with each index from 0 to ``chunk_total - 1`` once."""
    if not chunks:
        return False
    first = chunks[0]
    shared = (first.generation, first.body_version, first.body_contract)
    if any(
        (key.generation, key.body_version, key.body_contract, key.chunk_total)
        != (*shared, first.chunk_total)
        for key in chunks
    ):
        return False
    if shared != (row.generation, row.body_version, row.body_contract):
        return False
    total = first.chunk_total
    return total is not None and sorted(key.chunk_index for key in chunks) == list(
        range(total)
    )


def _chunk_set(document: _Document) -> ChunkSet:
    """The chunks of one documents row.

    The body version and contract number are those of the row that was
    read and cut, so that a reader can tell chunks of an older body from
    those of the current one.
    """
    record = document.record
    assert document.vectors is not None
    vectors = [vector for vector in document.vectors if vector is not None]
    # Every position has its vector, from the model or from the cache.
    assert len(vectors) == len(document.spans)
    total = len(document.spans)
    return ChunkSet(
        record.uid,
        record.generation,
        tuple(
            ChunkRow(
                uid=record.uid,
                generation=record.generation,
                chunk_index=index,
                source_start=start,
                source_end=end,
                vector=vector,
                filters=record.filters,
                body_version=record.body_version,
                body_contract=record.body_contract,
                chunk_total=total,
                embedding_key=None if document.keys is None else document.keys[index],
                created=record.created,
                modified=record.modified,
            )
            for index, ((start, end), vector) in enumerate(
                zip(document.spans, vectors, strict=True)
            )
        ),
    )


def _write(
    context: TickContext, backend: LanceBackend, sets: list[ChunkSet]
) -> tuple[set[str], int, set[str]]:
    """Write the chunk sets in one commit; set by set if that fails.

    Returns the uids whose set was stale, the rows written or removed and
    the uids whose write failed. Removed rows count like written ones: the
    table changed, and its upkeep is counted by them.
    """
    try:
        result = backend.replace_chunk_sets(context.chunks, context.documents, sets)
    except ConflictError:
        raise
    except Exception:
        stale: set[str] = set()
        rows = 0
        unwritten: set[str] = set()
        for one in sets:
            try:
                single = backend.replace_chunk_sets(
                    context.chunks, context.documents, [one]
                )
            except ConflictError:
                raise
            except Exception:
                unwritten.add(one.uid)
            else:
                stale.update(single.skipped_stale)
                rows += single.rows_written + single.rows_removed
        return stale, rows, unwritten
    return (
        set(result.skipped_stale),
        result.rows_written + result.rows_removed,
        set(),
    )


# -- rebuilding the chunks table ----------------------------------------------------

#: Details of a rebuild's result (the status page shows them).
SCHEDULED = "scheduled"
DONE = "done"


def schedule_rebuild(state: VectorState, blocker: str | None) -> tuple[bool, str]:
    """The first step of a rebuild: (ok, detail).

    Refused while this process could not embed (``blocker``); a mismatch of
    the model or an unfinished table is no reason to refuse, the rebuild
    is the way out of both. Only the record is written: the chunks stay
    until this step is committed, so a lost commit destroys nothing.
    """
    if blocker is not None:
        return False, blocker
    state.schedule_reset()
    return True, SCHEDULED


def finish_rebuild(
    context: TickContext, backend: LanceBackend, *, lease_ok: Callable[[], bool]
) -> tuple[bool, str] | None:
    """The second step: empty the table for the configured model.

    Runs in a later transaction than the first step, once that one is
    committed. Returns (ok, detail), or None when there is nothing to
    report: no rebuild is scheduled, or the lease is not held.

    The lease may have moved since the first step, to a process that
    cannot embed: then nothing is touched and the step waits. When this
    step's commit is lost, the record still asks for it and it runs again,
    emptying a table that is already empty.
    """
    state = context.state
    if not state.reset_pending:
        return None
    if context.blocker is not None:
        return False, context.blocker
    if context.contract is None:
        return False, reasons.EMBEDDING_UNAVAILABLE
    if not lease_ok():
        return None
    backend.reset_chunks_table(context.chunks, context.contract.dimension)
    # The new table has the key column.
    _note_key_column(backend, context.chunks, True)
    state.finish_reset(context.contract, epoch=context.epoch)
    return True, DONE


# -- a site ---------------------------------------------------------------------------

#: The registry prefix of the settings, and the action's name in the
#: requests of the status page.
_SETTINGS_PREFIX = "collective.lancedb"
REBUILD_ACTION = "vector_rebuild"


#: The values of ``site_search_mode``.
SITE_SEARCH_MODES = ("keyword", "hybrid")


def site_search_mode(site: Any) -> str:
    """How the site's search page ranks its results: ``keyword`` (also for
    a value that is not one of the modes, or no record) or ``hybrid``."""
    registry = getattr(site, "portal_registry", None)
    records = getattr(registry, "records", {})
    key = f"{_SETTINGS_PREFIX}.site_search_mode"
    value = records[key].value if key in records else None
    return "hybrid" if value == "hybrid" else "keyword"


def vector_settings(site: Any) -> tuple[bool, str]:
    """(vector search is turned on, the id of the configured model)."""
    registry = getattr(site, "portal_registry", None)
    records = getattr(registry, "records", {})

    def value(name: str, default: Any) -> Any:
        key = f"{_SETTINGS_PREFIX}.{name}"
        return records[key].value if key in records else default

    return bool(value("vector_enabled", False)), str(
        value("vector_model", DEFAULT_MODEL) or DEFAULT_MODEL
    )


def current_blocker(enabled: bool) -> str | None:
    """Why this process may not embed now (``embed_blocker`` with what the
    process has: the library, the site's setting, the thread count)."""
    try:
        threads = embedding_threads(os.environ)
    except ConfigurationError:
        # A value that is not a number: nothing is embedded with it.
        threads = None
    return embed_blocker(
        installed=fastembed_available(), enabled=enabled, threads=threads
    )


def _context(site: Any, state: VectorState) -> TickContext:
    from collective.lancedb.indexing.state import get_writer_state
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.site import active_table
    from collective.lancedb.site import site_id_of

    enabled, model_id = vector_settings(site)
    blocker = current_blocker(enabled)
    try:
        spec = resolve_spec(model_id)
    except UnknownModel:
        spec = None
    contract: EmbeddingContract | None = None if spec is None else contract_of(spec)
    provider: TickProvider | None = None
    cache: ModelSpec | None = None
    if blocker is None and spec is not None:
        # The worker's way of loading: it may download the model.
        provider = shared_provider(model_id, allow_download=True)
        cache = spec
    site_id = site_id_of(site)
    return TickContext(
        state=state,
        site_id=site_id,
        documents=active_table(site),
        chunks=chunks_table_name(site_id),
        writes_held=manifest.writes_held(site) is not None,
        blocker=blocker,
        contract=contract,
        epoch=epoch_of(get_writer_state(site)),
        provider=provider,
        cache_spec=cache,
    )


def after_apply(
    site: Any, backend: LanceBackend, batch: WriteBatch, result: BatchResult
) -> Mapping[TableName, int]:
    """``after_apply_changes`` for ``site`` (``SiteSession.after_apply``).

    Does nothing, and returns no rows, for a site that never had vector
    search turned on.
    """
    from collective.lancedb.site import site_id_of

    state = state_of(site)
    if state is None:
        return {}
    return after_apply_changes(
        state, backend, chunks_table_name(site_id_of(site)), batch, result
    )


def mark_missed(
    site: Any,
    error: BaseException | str,
    batch: WriteBatch | None = None,
    result: BatchResult | None = None,
) -> None:
    """Keep what a failed ``after_apply`` owed to the chunks.

    For the worker, after an error in the hook that it caught: the hook's
    own writes were undone, so what it noted is gone, and a later ACL
    update must not make old chunks pass for a body that was never
    embedded. Only the site's record is written; no table is touched.
    Nothing happens for a site without a record, or without chunks.

    With the ``batch`` and its ``result``, every uid the batch wrote is
    made pending: a body to embed, and also a delete or an ACL update,
    since nobody knows whether the hook reached the chunks before it
    failed. The tick removes the chunks of a document that is gone and
    writes the others anew with the document's present filters.

    Without them, which bodies were written is unknown: the chunks are
    compared with the documents. The chunks of a body written meanwhile
    carry an older body version: no search uses them, and the comparison
    embeds the document's present body.

    Should this raise, nothing has taken over what the batch owes: the
    caller must not commit the batch as done.
    """
    state = state_of(site)
    if state is None:
        return
    name = error if isinstance(error, str) else type(error).__name__
    if batch is None or result is None:
        state.count_failure(name)
        if state.state != ABSENT:
            state.missed = True
        return
    mark_missed_changes(state, batch, result, name)


def mark_missed_changes(
    state: VectorState, batch: WriteBatch, result: BatchResult, error: str
) -> None:
    """What ``mark_missed`` notes for a batch (the record only)."""
    if state.state == ABSENT:
        return
    state.count_failure(error)
    for uid, outcome in result.outcomes.items():
        if outcome is Outcome.WRITTEN:
            state.add_pending(uid)


#: The detail of a request for a site that has no record (the add-on is
#: not installed there).
NO_RECORD = "no_record"


def tick(
    site: Any,
    backend: LanceBackend,
    *,
    now: float,
    clock: Callable[[], float],
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[KeepAliveLike]],
) -> VectorizeReport:
    """One tick of embedding for ``site`` (in ``SiteSession.after_commit``).

    A scheduled rebuild is finished here first, in a tick of its own: the
    table is emptied and the embedding starts over with the next tick. The
    step's result is returned in ``rebuild_step``; recording it is the
    caller's part.
    """
    state = state_of(site)
    if state is None:
        return _report()
    context = _context(site, state)
    if context.writes_held:
        return _report()
    if state.reset_pending:
        outcome = finish_rebuild(context, backend, lease_ok=lease_ok)
        if outcome is None:
            return _report()
        ok, detail = outcome
        if ok:
            return _report(state_changed=True, rebuild_step=outcome)
        # A waiting step has the same answer tick after tick: it is handed
        # out until it is recorded, and then no more.
        return _report(
            unavailable=detail,
            rebuild_step=None if _recorded(site, outcome) else outcome,
        )
    return run_tick(
        context, backend, clock=clock, lease_ok=lease_ok, keepalive=keepalive
    )


def _recorded(site: Any, outcome: tuple[bool, str]) -> bool:
    """Whether ``outcome`` is the result already recorded for the rebuild."""
    from collective.lancedb.maintenance import requests

    known = requests.results(site).get(REBUILD_ACTION)
    return known is not None and (known["ok"], known["detail"]) == outcome


def request_rebuild(site: Any) -> tuple[bool, str]:
    """The first step of the action ``vector_rebuild`` for ``site``.

    Called by the worker when the action was asked for; the worker commits
    and records the result. The table is emptied by a later tick.
    """
    state = state_of(site)
    if state is None:
        return False, NO_RECORD
    enabled, _ = vector_settings(site)
    return schedule_rebuild(state, current_blocker(enabled))


#: The action that makes the approximate index of the vectors, and the
#: results it records besides those of ``backend.build_vector_index``.
INDEX_ACTION = "vector_index"
INDEX_VECTOR_OFF = "vector_off"
INDEX_NO_CHUNKS = "no_chunks_table"
INDEX_SKIPPED_REBUILDING = "skipped_rebuilding"
INDEX_INTERRUPTED = "interrupted"


def build_vector_index(
    site: Any,
    backend: LanceBackend,
    *,
    lease_ok: Callable[[], bool],
    keepalive: Callable[[], AbstractContextManager[KeepAliveLike]],
) -> str:
    """The action ``vector_index`` for ``site``: make the chunks table's
    approximate index, or make it again. Returns the result's word.

    Not on chunks about to be replaced: neither while the vectors are
    built again nor while writes are held. The call cannot be stopped
    halfway; it runs while the lease is kept alive, and the worker writes
    nothing more in that tick when the keepalive ended meanwhile.
    """
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.site import site_id_of

    state = state_of(site)
    enabled, _ = vector_settings(site)
    if state is None or state.state == ABSENT or current_blocker(enabled) is not None:
        return INDEX_VECTOR_OFF
    # A rebuild asked for makes the state building at once, before the
    # table is emptied.
    if manifest.writes_held(site) is not None or state.state == BUILDING:
        return INDEX_SKIPPED_REBUILDING
    chunks = chunks_table_name(site_id_of(site))
    if not backend.table_exists(chunks):
        return INDEX_NO_CHUNKS
    if not lease_ok():
        return INDEX_INTERRUPTED
    with keepalive():
        return backend.build_vector_index(chunks)


def mark_index_building(site: Any, *, now: float) -> None:
    """The worker took the request ``vector_index``: the index is made in
    a later transaction, and the status page shows the mark meanwhile."""
    state = state_of(site)
    if state is not None:
        state.mark_index_building(now)


def clear_index_building(site: Any) -> None:
    """The request's result is written, or a new writer took the lease."""
    state = state_of(site)
    if state is not None:
        state.clear_index_building()


def retry_failed(site: Any) -> int:
    """The action ``vector_retry_failed``: make the given-up documents
    pending again. Returns how many there were."""
    state = state_of(site)
    return 0 if state is None else state.retry_failed()


def request_rescan(site: Any) -> bool:
    """Ask for the chunks to be compared with every document.

    For a caller that knows that writes to the documents table may not
    have reached the chunks, and no more than that. The next tick that can
    embed starts the comparison: documents whose chunks are of another
    generation are embedded again, and chunks whose document is gone are
    removed. A table that answers goes on answering meanwhile.

    Only the site's record is written, so the request is committed, or
    undone, with the caller's transaction. False, and nothing is written,
    for a site without a record or without chunks (vector search was
    never turned on).
    """
    state = state_of(site)
    if state is None or state.state == ABSENT:
        return False
    state.missed = True
    return True


def preload_site(site: Any, *, reader: bool = False) -> bool:
    """Start loading the site's model in the background, if it can embed.

    A writer loads it to embed the documents, and may download it. A
    reader loads it only for a site whose search page is hybrid (anyone's
    first search there would load it in the request), and never downloads:
    a request never does either. True when a load was started.
    """
    enabled, model_id = vector_settings(site)
    if current_blocker(enabled) is not None:
        return False
    if reader and site_search_mode(site) != "hybrid":
        return False
    try:
        resolve_spec(model_id)
    except UnknownModel:
        return False
    return shared_provider(model_id, allow_download=not reader).start_preload()


def preload_if_enabled(db: Any, *, reader: bool = False) -> int:
    """Start loading the models of every site that can embed.

    For the worker's process, once after it started, and for a reader,
    once with its first request; in a thread of its own. Returns the
    number of loads started. Nothing is written to the database.
    """
    import transaction

    from collective.lancedb.indexing.plone import PloneSiteSource

    source = PloneSiteSource()
    started = 0
    connection = db.open()
    try:
        for site_id in source.site_ids(connection):
            with source.open(connection, site_id) as session:
                started += preload_site(session.site, reader=reader)
    finally:
        transaction.abort()
        connection.close()
    return started
