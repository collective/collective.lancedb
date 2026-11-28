"""A writer that lost its turn must not put old chunks back.

Two connections to one directory, as two processes have them. The old
writer has planned its write (it compared the generations, it checked its
lease) and stops right before the merge; the new writer writes a newer
body and its chunks; then the old writer goes on.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/site"
NOW = datetime(2026, 4, 11, 12, 0, tzinfo=UTC)
DOCUMENTS = documents_table_name(SITE)
CHUNKS = chunks_table_name(SITE)
EVERYTHING = Predicate(SITE, UNRESTRICTED, ANY_TIME)
OLD = "old-writer"
PUBLIC = ("Anonymous",)
EDITORS = ("Editor",)


def gen(number: int) -> str:
    return f"{number:016x}"


def document(generation: int, acl: tuple[str, ...] = PUBLIC) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        "a",
        gen(generation),
        "t",
        None,
        "body",
        FilterColumns(acl, None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def chunk_set(
    generation: int, chunks: int, acl: tuple[str, ...] = PUBLIC, uid: str = "a"
) -> ChunkSet:
    # The source span tells whose chunk a row is: it starts at the generation.
    return ChunkSet(
        uid,
        gen(generation),
        tuple(
            ChunkRow(
                uid,
                gen(generation),
                index,
                generation * 100 + index,
                generation * 100 + index + 1,
                [1.0, 0.0, 0.0],
                FilterColumns(acl, None, None),
            )
            for index in range(chunks)
        ),
    )


class Pair:
    """The old and the new writer on one directory."""

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.old = EmbeddedBackend(path)
        self.new = EmbeddedBackend(path)
        self.new.ensure_table(DOCUMENTS)
        self.new.ensure_chunks_table(CHUNKS, 3)
        self.planned = threading.Event()
        self.go_on = threading.Event()
        for name in ("plan_chunk_sets", "plan_filter_updates"):
            monkeypatch.setattr(embedded, name, self._pausing(getattr(embedded, name)))

    def _pausing(self, plan: Callable[..., Any]) -> Callable[..., Any]:
        def paused(*args: Any, **kw: Any) -> Any:
            result = plan(*args, **kw)
            if threading.current_thread().name == OLD:
                self.planned.set()
                assert self.go_on.wait(30)
            return result

        return paused

    def write_document(self, record: Any) -> None:
        upserts = (record,) if isinstance(record, DocumentRecord) else ()
        deletes = (record,) if isinstance(record, Tombstone) else ()
        self.new.apply(
            DOCUMENTS, WriteBatch(upserts=upserts, deletes=deletes, indexed_at=NOW)
        )

    def overlap(self, old: Callable[[], Any], new: Callable[[], None]) -> Any:
        """Run ``old`` up to its merge, then ``new`` completely, then let
        ``old`` finish; what ``old`` returned."""
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["result"] = old()
            except BaseException as exc:  # shown by the test
                box["error"] = exc

        thread = threading.Thread(target=run, name=OLD)
        thread.start()
        assert self.planned.wait(30)
        new()
        self.go_on.set()
        thread.join(30)
        assert not thread.is_alive()
        if "error" in box:
            raise box["error"]
        return box["result"]

    def rows(self) -> list[tuple[str, int, str, int, tuple[str, ...]]]:
        """(uid, chunk index, generation, source start, ACL) of every chunk,
        read by a third connection."""
        reader = EmbeddedBackend(self.old._uri)
        found = reader._rows(reader._handle(CHUNKS), "uid IS NOT NULL")
        return sorted(
            (
                row["uid"],
                row["chunk_index"],
                row["generation"],
                row["source_start"],
                tuple(row["allowed_roles_and_users"]),
            )
            for row in found
        )


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pair:
    return Pair(tmp_path / "db", monkeypatch)


def rows_of(chunks: ChunkSet) -> list[tuple[str, int, str, int, tuple[str, ...]]]:
    return [
        (
            row.uid,
            row.chunk_index,
            row.generation,
            row.source_start,
            tuple(row.filters.allowed_roles_and_users),
        )
        for row in chunks.rows
    ]


def start(pair: Pair, chunks: int = 2) -> None:
    """The document at generation 2 with chunks of generation 1."""
    pair.write_document(document(1))
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(1, chunks)])
    pair.write_document(document(2))


@pytest.mark.parametrize(
    ("old_chunks", "new_chunks"),
    [(3, 3), (5, 2), (1, 3)],
    ids=["same", "more", "fewer"],
)
def test_old_writer_does_not_put_old_chunks_back(
    pair: Pair, old_chunks: int, new_chunks: int
) -> None:
    start(pair)
    newer = chunk_set(3, new_chunks, EDITORS)

    def new() -> None:
        pair.write_document(document(3, EDITORS))
        pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(
            CHUNKS, DOCUMENTS, [chunk_set(2, old_chunks)]
        ),
        new,
    )
    # The chunks are the new writer's, all of them and nothing else.
    assert pair.rows() == rows_of(newer)
    # And the old writer is told: its set was not written.
    assert result.skipped_stale == ("a",)
    assert result.rows_written == 0


def test_old_writer_does_not_bring_back_chunks_of_a_deleted_document(
    pair: Pair,
) -> None:
    start(pair)

    def new() -> None:
        pair.write_document(Tombstone(SITE, "a", gen(3)))
        pair.new.delete_chunks(CHUNKS, ["a"])

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(2, 2)]),
        new,
    )
    assert pair.rows() == []
    assert result.skipped_missing == ("a",)
    assert result.rows_written == 0


def test_old_writer_leaves_no_chunks_of_a_body_that_was_replaced(pair: Pair) -> None:
    # The new writer wrote the newer body and has not embedded it yet. The
    # old writer's chunks are of a body that is gone: they must not stay as
    # if the document were embedded. The new writer embeds it later.
    start(pair)

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(2, 2)]),
        lambda: pair.write_document(document(3, EDITORS)),
    )
    assert result.skipped_stale == ("a",)
    assert all(row[2] != gen(2) for row in pair.rows())
    later = chunk_set(3, 1, EDITORS)
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [later])
    assert pair.rows() == rows_of(later)


def test_other_documents_of_the_same_write_are_written(pair: Pair) -> None:
    start(pair)
    pair.new.apply(
        DOCUMENTS,
        WriteBatch(
            upserts=(
                DocumentRecord(
                    SITE,
                    "b",
                    gen(2),
                    "t",
                    None,
                    "b",
                    FilterColumns(PUBLIC, None, None),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                ),
            ),
            indexed_at=NOW,
        ),
    )
    newer = chunk_set(3, 1, EDITORS)
    other = chunk_set(2, 2, uid="b")

    def new() -> None:
        pair.write_document(document(3, EDITORS))
        pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(
            CHUNKS, DOCUMENTS, [chunk_set(2, 3), other]
        ),
        new,
    )
    assert pair.rows() == rows_of(newer) + rows_of(other)
    assert result.skipped_stale == ("a",)
    assert result.rows_written == 2


def test_writing_the_same_generation_again_is_not_refused(pair: Pair) -> None:
    # A tick that was aborted writes the same generation once more.
    start(pair)
    first = chunk_set(2, 3)
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [first])
    again = chunk_set(2, 2, EDITORS)
    result = pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [again])
    assert pair.rows() == rows_of(again)
    assert (result.rows_written, result.rows_removed, result.skipped_stale) == (
        2,
        1,
        (),
    )


def test_old_writer_does_not_put_an_old_permission_back(pair: Pair) -> None:
    start(pair)
    newer = chunk_set(3, 2, EDITORS)

    def new() -> None:
        pair.write_document(document(3, EDITORS))
        pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])

    written = pair.overlap(
        lambda: pair.old.update_chunk_filters(
            CHUNKS, [FilterUpdate(SITE, "a", gen(2), FilterColumns(PUBLIC, None, None))]
        ),
        new,
    )
    assert pair.rows() == rows_of(newer)
    # No row was written: nothing to count towards the table's upkeep.
    assert written == 0


def test_permission_update_of_the_same_generation_is_written(pair: Pair) -> None:
    start(pair, chunks=2)
    written = pair.old.update_chunk_filters(
        CHUNKS, [FilterUpdate(SITE, "a", gen(1), FilterColumns(EDITORS, None, None))]
    )
    assert written == 2
    assert [row[4] for row in pair.rows()] == [EDITORS, EDITORS]


def test_chunks_of_a_document_without_a_row_go_whatever_the_set_names(
    pair: Pair,
) -> None:
    # The tick removes the chunks of a document that is gone with an empty
    # set that names no generation of its own: there is nothing to compare.
    start(pair, chunks=2)
    pair.new.delete_rows(DOCUMENTS, ["a"])
    result = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [ChunkSet("a", gen(0), ())])
    assert pair.rows() == []
    assert (result.skipped_missing, result.rows_removed) == (("a",), 2)


def test_racing_chunk_merges_keep_the_newer_generation(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both writers have planned and merge at once: the old one a set of the
    # row it read, the new one a set of the newer row it wrote itself.
    # Whichever commits first, the chunks end as the new writer's. Its
    # write may be refused once while the old writer's rows are in its
    # way; then it writes again, as the next tick does.
    monkeypatch.undo()  # the pausing plans of the fixture are not used here
    real_plan = embedded.plan_chunk_sets
    pair.write_document(document(1))
    for round_ in range(10):
        base = 10 * (round_ + 1)
        pair.write_document(document(base + 1))
        barrier = threading.Barrier(2)
        calls: dict[str, int] = {}

        def together(
            *args: Any, barrier: Any = barrier, calls: Any = calls, **kw: Any
        ) -> Any:
            plan = real_plan(*args, **kw)
            name = threading.current_thread().name
            calls[name] = calls.get(name, 0) + 1
            if calls[name] == 1:
                # Only the first plan of each writer: the checks that
                # follow the merge are not held back.
                barrier.wait(30)
            return plan

        monkeypatch.setattr(embedded, "plan_chunk_sets", together)
        older = chunk_set(base + 1, 3 if round_ % 2 else 1)
        newer = chunk_set(base + 2, 2, EDITORS)
        found: dict[str, Any] = {}

        def old(older: Any = older, found: Any = found) -> None:
            try:
                found["old"] = pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [older])
            except BackendError as error:
                found["old"] = error

        def new(newer: Any = newer, found: Any = found, base: int = base) -> None:
            # Its own document write comes first, as in a tick.
            pair.write_document(document(base + 2, EDITORS))
            try:
                found["new"] = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
            except BackendError as error:
                found["new"] = error

        threads = [
            threading.Thread(target=old, name="old"),
            threading.Thread(target=new, name="new"),
        ]
        for thread in threads if round_ % 2 else threads[::-1]:
            thread.start()
        for thread in threads:
            thread.join(60)
            assert not thread.is_alive()
        monkeypatch.setattr(embedded, "plan_chunk_sets", real_plan)
        if isinstance(found["new"], BackendError):
            found["new"] = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
        assert found["new"].rows_written == 2, round_
        if not isinstance(found["old"], BackendError):
            assert found["old"].skipped_stale == ("a",), round_
            assert found["old"].rows_written == 0, round_
        assert pair.rows() == rows_of(newer), round_


def test_write_that_lacks_a_row_is_an_error(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The table took all but one row of the set: every chunk there is of
    # the right generation, and still the document is not written.
    start(pair)
    real = EmbeddedBackend._merge_chunks

    merges: list[int] = []

    def short(self: Any, handle: Any, plan: Any, bounds: Any) -> int:
        merges.append(len(plan.rows))
        plan.rows.pop()
        removed: int = real(self, handle, plan, bounds)
        return removed

    monkeypatch.setattr(EmbeddedBackend, "_merge_chunks", short)
    with pytest.raises(BackendError):
        pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(2, 3)])
    assert [row[2] for row in pair.rows()] == [gen(2), gen(2)]
    # The set was written anew once, and not again and again.
    assert merges == [3, 3]
    monkeypatch.setattr(EmbeddedBackend, "_merge_chunks", real)
    result = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(2, 3)])
    assert result.rows_written == 3
    assert pair.rows() == rows_of(chunk_set(2, 3))


# -- the same key twice --------------------------------------------------------


def write_at_once(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, chunks: ChunkSet
) -> None:
    """Both writers plan the same set for a document without chunks and
    merge at once: two inserts of the same rows, which both go through."""
    real_plan = embedded.plan_chunk_sets
    barrier = threading.Barrier(2)
    calls: dict[str, int] = {}

    def together(*args: Any, **kw: Any) -> Any:
        plan = real_plan(*args, **kw)
        name = threading.current_thread().name
        calls[name] = calls.get(name, 0) + 1
        if calls[name] == 1:
            barrier.wait(30)
        return plan

    monkeypatch.setattr(embedded, "plan_chunk_sets", together)

    def write(backend: EmbeddedBackend) -> None:
        # The writer that came second may be refused.
        with contextlib.suppress(BackendError):
            backend.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunks])

    threads = [
        threading.Thread(target=write, args=(backend,), name=name)
        for name, backend in (("one", pair.old), ("two", pair.new))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive()
    monkeypatch.setattr(embedded, "plan_chunk_sets", real_plan)


def add_copy_of_every_chunk(pair: Pair) -> None:
    """Put every chunk in the table a second time, as two inserts that
    committed at once leave them."""
    handle = pair.new._writer(CHUNKS)
    handle.add(handle.search().limit(None).to_arrow())


def test_two_writers_inserting_the_same_set_leave_one_set(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    pair.write_document(document(1))
    first = chunk_set(1, 2)
    for round_ in range(5):
        pair.new.delete_chunks(CHUNKS, ["a"])
        write_at_once(pair, monkeypatch, first)
        # However the two commits fell, the next write of the document goes
        # through and leaves each chunk once.
        result = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [first])
        assert result.rows_written == 2, round_
        assert pair.rows() == rows_of(first), round_


@pytest.mark.parametrize("edited", [False, True], ids=["same", "edited"])
def test_document_with_doubled_chunks_can_be_written(pair: Pair, edited: bool) -> None:
    # Each chunk is in the table twice. Writing the document again, or
    # after an edit, removes the doubles instead of failing for good.
    pair.write_document(document(1))
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(1, 3)])
    add_copy_of_every_chunk(pair)
    assert len(pair.rows()) == 6
    generation = 2 if edited else 1
    if edited:
        pair.write_document(document(2, EDITORS))
    chunks = chunk_set(generation, 2, EDITORS)
    result = pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunks])
    assert result.rows_written == 2
    # Six rows became two: four are gone.
    assert result.rows_removed == 4
    assert result.skipped_stale == ()
    assert pair.rows() == rows_of(chunks)
    again = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunks])
    assert (again.rows_written, again.rows_removed) == (2, 0)


def test_doubled_chunks_of_another_document_are_left_alone(pair: Pair) -> None:
    # Only the documents of the write are looked at.
    pair.write_document(document(1))
    pair.new.apply(
        DOCUMENTS,
        WriteBatch(
            upserts=(
                DocumentRecord(
                    SITE,
                    "b",
                    gen(1),
                    "t",
                    None,
                    "b",
                    FilterColumns(PUBLIC, None, None),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                ),
            ),
            indexed_at=NOW,
        ),
    )
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(1, 1, uid="b")])
    add_copy_of_every_chunk(pair)
    chunks = chunk_set(1, 2)
    result = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunks])
    assert (result.rows_written, result.rows_removed) == (2, 0)
    assert pair.rows() == rows_of(chunks) + rows_of(chunk_set(1, 1, uid="b")) * 2


# -- overlaps after the plan: around the removals --------------------------------
#
# What follows is not prevented. The removals below carry no condition that
# could spare another writer's rows, and a check made afterwards cannot put
# back what is gone. The tests fix the order of events and show what is
# left, and that the document gets its chunks again with its next write.


def test_document_written_before_chunks_ahead_of_its_row_are_removed(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The old writer restores chunks after the table was taken back: the
    # row is at generation 1, the chunks at 3. It has merged, read the
    # documents again, found the chunks ahead of the row, and stops right
    # before removing them. The new writer writes the document and its
    # chunks at generation 5. Then the old writer goes on.
    monkeypatch.undo()  # this test pauses elsewhere than at the plan
    pair.write_document(document(1))
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(1, 1)])
    # As after going back: chunks of a later generation than the row.
    pair.new.delete_rows(DOCUMENTS, ["a"])
    pair.write_document(document(3))
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(3, 3)])
    pair.new.delete_rows(DOCUMENTS, ["a"])
    pair.write_document(document(1))
    real = EmbeddedBackend._chunks_amiss

    def paused(self: Any, handle: Any, items: Any, bounds: Any) -> Any:
        found = real(self, handle, items, bounds)
        if threading.current_thread().name == OLD and not pair.planned.is_set():
            # It has seen the chunks ahead of the row; nothing is removed yet.
            assert found[0] == ["a"]
            pair.planned.set()
            assert pair.go_on.wait(30)
        return found

    monkeypatch.setattr(EmbeddedBackend, "_chunks_amiss", paused)
    newer = chunk_set(5, 2, EDITORS)

    def new() -> None:
        pair.write_document(document(5, EDITORS))
        result = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
        assert result.rows_written == 2
        assert pair.rows() == rows_of(newer)

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(CHUNKS, DOCUMENTS, [chunk_set(1, 2)]),
        new,
    )
    # The old writer removed everything newer than its set, the new
    # writer's chunks with it. It then saw that the document had been
    # written, took its own rows out again and reports its set as not
    # written. The document is left without chunks.
    assert result.skipped_stale == ("a",)
    assert result.rows_written == 0
    assert pair.rows() == []
    # Nothing of an older body is left, and the next write of the document
    # (its next edit, or a comparison of every document) gives it chunks.
    again = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
    assert again.rows_written == 2
    assert pair.rows() == rows_of(newer)


def test_document_made_again_while_its_chunks_are_cleared_as_gone(
    pair: Pair,
) -> None:
    # The old writer found no row for the document and is about to remove
    # its chunks, all of them, whatever their generation. It stops right
    # before the merge. The new writer makes the document again and writes
    # its chunks. Then the old writer goes on.
    start(pair)
    pair.new.delete_rows(DOCUMENTS, ["a"])
    newer = chunk_set(3, 2, EDITORS)

    def new() -> None:
        pair.write_document(document(3, EDITORS))
        pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
        assert pair.rows() == rows_of(newer)

    result = pair.overlap(
        lambda: pair.old.replace_chunk_sets(
            CHUNKS, DOCUMENTS, [ChunkSet("a", gen(0), ())]
        ),
        new,
    )
    # The removal went through: the old writer reports the document as
    # gone, and nothing reads the documents again for a set that had no
    # rows to take back. The new document is left without chunks.
    assert result.skipped_missing == ("a",)
    assert result.rows_removed == 2
    assert pair.rows() == []
    again = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
    assert again.rows_written == 2
    assert pair.rows() == rows_of(newer)


def test_chunks_removed_by_uid_after_the_document_was_made_again(pair: Pair) -> None:
    # The other removal without a condition: by uid, as for a deleted
    # document or for chunks whose document a comparison did not find. It
    # is one call, so the order is simply: decided, then made again, then
    # removed.
    start(pair)
    pair.new.delete_rows(DOCUMENTS, ["a"])
    newer = chunk_set(3, 2, EDITORS)
    pair.write_document(document(3, EDITORS))
    pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
    assert pair.old.delete_chunks(CHUNKS, ["a"]) == 2
    assert pair.rows() == []
    again = pair.new.replace_chunk_sets(CHUNKS, DOCUMENTS, [newer])
    assert again.rows_written == 2
    assert pair.rows() == rows_of(newer)
