"""Keep the chunks table in step with the documents table.

Two things happen on the worker's side. Right after a batch of documents
was written, ``after_apply_changes`` notes what that means for the chunks:
a written body is to be embedded, a deleted document loses its chunks, a
changed ACL is copied to its chunks. Later, outside that write, the
pending documents are embedded.

Noting the changes needs no model, so it goes on while vector search is
turned off, not installed or without a thread count; only the embedding
waits.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field

from ZODB.POSException import ConflictError

from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.vector.availability import ABSENT
from collective.lancedb.vector.state import VectorState

#: Documents embedded in one tick.
DOCS_PER_TICK = 8
#: Chunks embedded in one tick, from the second document on: the first
#: document is taken whole, whatever its size.
CHUNKS_PER_TICK = 64
#: Documents whose generation the building scan looks at in one tick.
CURSOR_SCAN = 500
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
    #: Rows written to the chunks table: {table: rows}.
    written: Mapping[TableName, int] = field(default_factory=dict)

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
) -> None:
    """Note what a written batch of documents means for the chunks.

    Called in the transaction of the write, after the documents table took
    the batch. A site that never had vector search is left alone.

    A failing write to the chunks table does not fail the keyword write it
    comes with: it is counted and a comparison of all chunks is asked for.
    A ``ConflictError`` is never caught.
    """
    if state.state == ABSENT:
        return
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
        else:
            updates.append(update)
    if state.reset_pending:
        # The table is about to be emptied.
        return
    try:
        if removed:
            backend.delete_chunks(chunks, removed)
        if updates:
            backend.update_chunk_filters(chunks, updates)
    except ConflictError:
        raise
    except Exception as exc:
        state.chunk_write_failed(type(exc).__name__)
