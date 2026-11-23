"""The record of what is embedded, and what a batch of writes does to it."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from BTrees.OOBTree import OOBTree
from BTrees.OOBTree import OOTreeSet
from tests.versions import TEST_VERSION
from ZODB.POSException import ConflictError

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import spec_of
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector.availability import ABSENT
from collective.lancedb.vector.availability import BUILDING
from collective.lancedb.vector.availability import READY
from collective.lancedb.vector.state import KEY
from collective.lancedb.vector.state import TRUNCATED
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import new_record
from collective.lancedb.vector.vectorize import after_apply_changes

SITE = "/site"
NOW = datetime(2026, 4, 11, tzinfo=UTC)
DOCUMENTS = documents_table_name(SITE)
CHUNKS = chunks_table_name(SITE)
CONTRACT = contract_of(spec_of(DEFAULT_MODEL))
PUBLIC = FilterColumns(("Anonymous",), None, None)
EDITORS = FilterColumns(("Editor",), None, None)


def gen(number: int) -> str:
    return f"{number:016x}"


def record(uid: str, generation: int = 1) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        uid,
        gen(generation),
        "t",
        None,
        "body",
        PUBLIC,
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def ready_state() -> VectorState:
    state = VectorState(new_record())
    state.start_building(CONTRACT, epoch=1)
    state.finish_building()
    return state


class World:
    """A fake backend with a documents and a chunks table, and a state."""

    def __init__(self, state: VectorState | None = None) -> None:
        self.backend = FakeBackend()
        self.backend.ensure_table(DOCUMENTS)
        self.backend.ensure_chunks_table(CHUNKS, 2)
        self.state = ready_state() if state is None else state

    def write(self, *items: Any) -> BatchResult:
        """Apply a batch to the documents table, then tell the vector side."""
        batch = WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
            indexed_at=NOW,
        )
        result = self.backend.apply(DOCUMENTS, batch)
        after_apply_changes(self.state, self.backend, CHUNKS, batch, result)
        return result

    def embed(self, uid: str, generation: int, filters: FilterColumns = PUBLIC) -> None:
        """Put chunks in place as a finished embedding would."""
        rows = tuple(
            ChunkRow(uid, gen(generation), index, 0, 4, (1.0, 0.0), filters)
            for index in range(2)
        )
        self.backend.replace_chunk_sets(
            CHUNKS, DOCUMENTS, [ChunkSet(uid, gen(generation), rows)]
        )
        self.state.embedded(uid, truncated=False)

    def chunk_uids(self, *tokens: str) -> set[str]:
        predicate = Predicate(SITE, Tokens(tokens or ("Anonymous",)), ANY_TIME)
        page = self.backend.search_vector(CHUNKS, predicate, (1.0, 0.0), limit=100)
        return {hit.uid for hit in page.hits}


# -- the record -----------------------------------------------------------------


def test_new_record_is_absent_and_holds_builtin_types() -> None:
    assert KEY == "collective.lancedb.vector"
    record_ = new_record()
    state = VectorState(record_)
    assert state.state == ABSENT
    assert state.contract is None
    assert state.cursor_uid == ""
    assert (state.missed, state.reset_pending) == (False, False)
    assert (state.truncated_docs, state.after_apply_failures) == (0, 0)
    assert isinstance(record_[TRUNCATED], OOTreeSet)
    assert state.epoch_seen is None
    assert (len(state.pending), len(state.failed)) == (0, 0)
    assert isinstance(record_["pending"], OOBTree)
    assert isinstance(record_["failed"], OOBTree)
    plain = {
        key: value
        for key, value in record_.items()
        if key not in ("pending", "failed", TRUNCATED)
    }
    assert all(
        value is None or type(value) in (str, int, bool, dict)
        for value in plain.values()
    )


def test_building_and_ready() -> None:
    state = VectorState(new_record())
    state.start_building(CONTRACT, epoch=7)
    assert state.state == BUILDING
    assert state.contract == CONTRACT
    assert state.epoch_seen == 7
    state.cursor_uid = "m"
    state.finish_building()
    assert state.state == READY
    assert state.cursor_uid == ""
    # The contract is stored as a plain dict.
    assert type(state._record["contract"]) is dict


def test_unchanged_values_are_not_written_again() -> None:
    # Every assignment to a persistent mapping makes the transaction write it.
    class Counting(dict):  # type: ignore[type-arg]
        writes = 0

        def __setitem__(self, key: str, value: Any) -> None:
            Counting.writes += 1
            super().__setitem__(key, value)

    record_ = Counting(new_record())
    state = VectorState(record_)
    Counting.writes = 0
    state.missed = False
    state.cursor_uid = ""
    state.see_epoch(None)  # type: ignore[arg-type]
    assert Counting.writes == 0
    state.missed = True
    assert Counting.writes == 1


def test_epoch_change_sets_missed_and_restarts_cursor() -> None:
    state = ready_state()
    assert state.see_epoch(1) is False
    assert state.see_epoch(2) is True
    assert state.missed
    assert state.epoch_seen == 2
    # The rescan starts from the first document.
    assert state.restart_if_missed() is True
    assert (state.state, state.cursor_uid, state.missed) == (READY, "", False)
    assert state.scanning
    assert state.contract == CONTRACT


def test_same_epoch_does_nothing() -> None:
    state = ready_state()
    assert state.see_epoch(1) is False
    assert not state.missed
    assert state.restart_if_missed() is False
    assert state.state == READY


def test_first_epoch_seen_is_not_a_change() -> None:
    state = VectorState(new_record())
    assert state.see_epoch(5) is False
    assert state.epoch_seen == 5
    assert not state.missed


def test_missed_restarts_cursor() -> None:
    state = ready_state()
    state.cursor_uid = "x"
    state.missed = True
    assert state.restart_if_missed() is True
    assert (state.state, state.cursor_uid, state.missed) == (READY, "", False)
    assert state.scanning
    # Pending and failed uids stay: they are still not embedded.
    state.add_pending("a")
    state.missed = True
    state.restart_if_missed()
    assert list(state.pending) == ["a"]


def test_absent_site_never_restarts_a_scan() -> None:
    # Without chunks there is nothing to compare.
    absent = VectorState(new_record())
    absent.missed = True
    assert absent.restart_if_missed() is False
    assert absent.state == ABSENT


def test_the_writer_epoch_is_the_only_rescan_signal() -> None:
    # Whoever puts the documents table back raises the writer's epoch; the
    # tick hands it to see_epoch. There is no second way in.
    assert not hasattr(VectorState, "bump_epoch")


def test_failed_after_max_attempts() -> None:
    state = ready_state()
    state.add_pending("a")
    for attempt in range(1, 5):
        assert state.note_failure("a", "embedding_failed", limit=5) is False
        assert state.pending["a"] == attempt
    assert state.note_failure("a", "chunk_write_failed", limit=5) is True
    assert "a" not in state.pending
    assert dict(state.failed) == {"a": ("chunk_write_failed", None, None)}
    assert state.is_unreflected("a")
    # A uid that was not pending (found by the cursor) starts counting.
    assert state.note_failure("b", "chunking_failed", limit=5) is False
    assert state.pending["b"] == 1


def test_retry_failed_moves_everything_back() -> None:
    state = ready_state()
    state.note_failure("a", "embedding_failed", limit=1)
    state.note_failure("b", "embedding_failed", limit=1)
    assert state.retry_failed() == 2
    assert dict(state.pending) == {"a": 0, "b": 0}
    assert len(state.failed) == 0
    assert state.retry_failed() == 0


# -- after a batch of writes -----------------------------------------------------


def test_written_document_is_pending() -> None:
    world = World()
    world.write(record("a"), record("b"))
    assert dict(world.state.pending) == {"a": 0, "b": 0}
    assert world.state.is_unreflected("a")
    assert not world.state.is_unreflected("c")


def test_stale_write_is_not_pending() -> None:
    world = World()
    world.write(record("a", 5))
    world.embed("a", 5)
    assert not world.state.is_unreflected("a")
    # An older write lost against the row: nothing new to embed.
    world.write(record("a", 3))
    assert not world.state.is_unreflected("a")


def test_new_edit_moves_uid_from_failed_to_pending() -> None:
    world = World()
    world.write(record("a", 1))
    for _ in range(5):
        world.state.note_failure("a", "embedding_failed", limit=5)
    assert dict(world.state.failed) == {"a": ("embedding_failed", None, None)}
    world.write(record("a", 2))
    # A new body gets its own five attempts.
    assert dict(world.state.pending) == {"a": 0}
    assert len(world.state.failed) == 0
    # Also when the old body had not been given up yet.
    world.state.note_failure("a", "embedding_failed", limit=5)
    world.state.note_failure("a", "embedding_failed", limit=5)
    assert dict(world.state.pending) == {"a": 2}
    world.write(record("a", 3))
    assert dict(world.state.pending) == {"a": 0}


def test_tombstone_leaves_pending_and_failed() -> None:
    world = World()
    world.write(record("a"), record("b"), record("c"))
    world.embed("a", 1)
    world.embed("c", 1)
    world.state.note_failure("b", "embedding_failed", limit=1)
    world.state.add_pending("c")
    assert world.chunk_uids() == {"a", "c"}
    world.write(
        Tombstone(SITE, "a", gen(2)),
        Tombstone(SITE, "b", gen(2)),
        Tombstone(SITE, "c", gen(2)),
    )
    assert (len(world.state.pending), len(world.state.failed)) == (0, 0)
    assert world.chunk_uids() == set()


def test_filter_update_reaches_chunks_of_embedded_documents() -> None:
    world = World()
    world.write(record("a"))
    world.embed("a", 1)
    world.write(FilterUpdate(SITE, "a", gen(2), EDITORS))
    assert world.chunk_uids("Editor") == {"a"}
    assert world.chunk_uids("Anonymous") == set()
    # The chunks carry the new generation; nothing is embedded for it.
    assert world.backend.chunk_generations(CHUNKS, ["a"]) == {"a": gen(2)}
    assert not world.state.is_unreflected("a")


def test_acl_update_on_pending_uid_deletes_its_chunks() -> None:
    world = World()
    world.write(record("a", 1))
    world.embed("a", 1)
    world.write(record("a", 2))  # a new body, not embedded yet
    assert world.chunk_uids() == {"a"}
    world.write(FilterUpdate(SITE, "a", gen(3), EDITORS))
    # The old vectors must not get the new, other ACL, nor keep the old one.
    assert world.chunk_uids("Editor") == set()
    assert world.chunk_uids("Anonymous") == set()
    assert world.backend.count_chunks(CHUNKS) == 0
    assert dict(world.state.pending) == {"a": 0}


def test_acl_update_on_failed_uid_deletes_its_chunks() -> None:
    world = World()
    world.write(record("a", 1))
    world.embed("a", 1)
    world.write(record("a", 2))
    world.state.note_failure("a", "embedding_failed", limit=1)
    assert dict(world.state.failed) == {"a": ("embedding_failed", None, None)}
    world.write(FilterUpdate(SITE, "a", gen(3), EDITORS))
    assert world.backend.count_chunks(CHUNKS) == 0
    # Still failed: an ACL change is not a new body.
    assert dict(world.state.failed) == {"a": ("embedding_failed", None, None)}
    assert len(world.state.pending) == 0


def test_filter_update_without_a_row_changes_nothing() -> None:
    world = World()
    world.write(FilterUpdate(SITE, "ghost", gen(1), EDITORS))
    assert (len(world.state.pending), world.state.missed) == (0, False)


def test_absent_state_touches_nothing() -> None:
    world = World(VectorState(new_record()))
    world.backend.drop_table(CHUNKS)
    world.write(record("a"))
    world.write(FilterUpdate(SITE, "a", gen(2), EDITORS), record("b"))
    world.write(Tombstone(SITE, "a", gen(3)))
    assert world.state.state == ABSENT
    assert (len(world.state.pending), len(world.state.failed)) == (0, 0)
    assert (world.state.missed, world.state.after_apply_failures) == (False, 0)
    assert not world.backend.table_exists(CHUNKS)


def test_building_state_collects_pending_too() -> None:
    state = VectorState(new_record())
    state.start_building(CONTRACT, epoch=1)
    world = World(state)
    world.write(record("a"))
    assert dict(world.state.pending) == {"a": 0}


def test_reset_pending_only_collects() -> None:
    # The chunks table is about to be emptied: nothing is written to it.
    world = World()
    world.write(record("a"), record("b"))
    world.embed("a", 1)
    world.embed("b", 1)
    world.state.reset_pending = True
    world.write(
        record("c"),
        Tombstone(SITE, "a", gen(2)),
        FilterUpdate(SITE, "b", gen(2), EDITORS),
    )
    assert dict(world.state.pending) == {"c": 0}
    assert world.chunk_uids("Anonymous") == {"a", "b"}
    assert (world.state.missed, world.state.after_apply_failures) == (False, 0)


class Failing(FakeBackend):
    """Fails the chunk writes it is told to."""

    def __init__(self) -> None:
        super().__init__()
        self.error: Exception | None = None

    def delete_chunks(self, table: Any, uids: Any) -> int:
        if self.error is not None:
            raise self.error
        return super().delete_chunks(table, uids)

    def update_chunk_filters(self, table: Any, updates: Any) -> int:
        if self.error is not None:
            raise self.error
        return super().update_chunk_filters(table, updates)


def failing_world() -> World:
    world = World()
    backend = Failing()
    backend.ensure_table(DOCUMENTS)
    backend.ensure_chunks_table(CHUNKS, 2)
    world.backend = backend
    return world


def test_chunk_failure_in_after_apply_sets_missed_and_does_not_raise() -> None:
    world = failing_world()
    world.write(record("a"), record("b"))
    world.embed("a", 1)
    world.embed("b", 1)
    world.backend.error = RuntimeError("the chunks table is broken")  # type: ignore[attr-defined]
    # Neither call raises: the keyword write of the same tick goes on.
    world.write(Tombstone(SITE, "a", gen(2)), record("c"))
    assert world.state.missed
    assert world.state.after_apply_failures == 1
    assert world.state.last_error == "RuntimeError"
    # What only needs the ZODB still happened.
    assert dict(world.state.pending) == {"c": 0}
    world.write(FilterUpdate(SITE, "b", gen(2), EDITORS))
    assert world.state.after_apply_failures == 2


def test_missing_chunks_table_sets_missed() -> None:
    world = World()
    world.write(record("a"))
    world.embed("a", 1)
    world.backend.drop_table(CHUNKS)
    world.write(Tombstone(SITE, "a", gen(2)))
    assert world.state.missed
    assert world.state.last_error == "TableMissing"


def test_conflict_error_in_after_apply_is_not_swallowed() -> None:
    world = failing_world()
    world.write(record("a"))
    world.embed("a", 1)
    world.backend.error = ConflictError()  # type: ignore[attr-defined]
    with pytest.raises(ConflictError):
        world.write(Tombstone(SITE, "a", gen(2)))
    # Left to the transaction's retry: not counted as a chunk failure.
    assert (world.state.missed, world.state.after_apply_failures) == (False, 0)


def test_delete_and_filter_update_need_no_embedding() -> None:
    # after_apply_changes takes neither the settings nor a provider: it acts
    # the same when vector search is off, not installed or without threads.
    import inspect

    assert list(inspect.signature(after_apply_changes).parameters) == [
        "state",
        "backend",
        "chunks",
        "batch",
        "result",
    ]
