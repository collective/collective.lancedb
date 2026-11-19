"""A restored documents table must replace the newer chunks it supersedes."""

import json

import pytest
from tests.unit.vector.conftest import DIMENSION
from tests.unit.vector.conftest import NOW
from tests.unit.vector.conftest import SITE
from tests.unit.vector.conftest import World
from tests.unit.vector.conftest import gen

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name

pytestmark = pytest.mark.lancedb

PUBLIC = FilterColumns(("Anonymous",), None, None)


def test_rollback_rescan_replaces_newer_chunks_with_restored_body(tmp_path):
    world = World()
    world.backend = EmbeddedBackend(tmp_path / "db")
    try:
        restored = world.documents
        world.backend.ensure_table(restored)
        world.write(world.doc("a", 1, chunks=1), tell=False)
        active = documents_table_name(SITE, seq=2)
        world.backend.ensure_table(active)
        world.documents = active
        world.write(world.doc("a", 3, chunks=3), tell=False)
        world.run()
        assert world.state.state == "ready"
        assert world.backend.chunk_generations(world.chunks, ["a"]) == {"a": gen(3)}
        assert world.backend.count_chunks(world.chunks) == 3
        # The effect that rollback publishes: the previous documents table
        # is active again, and the writer epoch advances in the same commit.
        # This is the real vector tick; no lease race or failure is injected.
        world.documents = restored
        world.epoch = 2
        world.model.calls.clear()
        result = world.tick()
        world.backend.refresh(world.chunks)
        generations = world.backend.chunk_generations(world.chunks, ["a"])
        count = world.backend.count_chunks(world.chunks)
        next_tick = world.tick()
        observed = {
            "documents_generation": world.backend.row_states(restored, ["a"])[
                "a"
            ].generation,
            "chunks_generations": generations,
            "chunks_count": count,
            "state": world.state.state,
            "pending": list(world.state.pending),
            "failed": dict(world.state.failed),
            "missed": world.state.missed,
            "reported_done": result.done,
            "reported_written": result.written,
            "next_tick_progressed": next_tick.progressed,
            "embedded_texts": world.embedded_texts(),
        }
        print("ROLLBACK_RESULT " + json.dumps(observed, sort_keys=True))
        assert generations == {"a": gen(1)}, (
            "the rescan did not restore the chunks generation"
        )
        assert count == 1, "chunks absent from the restored body remain"
    finally:
        world.backend.close()


def test_waiting_document_gets_the_chunks_of_the_restored_row(tmp_path):
    # Not through the scan: the document was waiting to be embedded when
    # the table was taken back, and its chunks are of a later edit.
    world = World()
    world.backend = EmbeddedBackend(tmp_path / "db")
    try:
        restored = world.documents
        world.backend.ensure_table(restored)
        world.write(world.doc("a", 1, chunks=2), world.doc("b", 1), tell=False)
        active = documents_table_name(SITE, seq=2)
        world.backend.ensure_table(active)
        world.documents = active
        world.write(world.doc("a", 3, chunks=3), world.doc("b", 1), tell=False)
        world.run()
        assert world.backend.chunk_generations(world.chunks, ["a"]) == {"a": gen(3)}
        world.documents = restored
        world.state.add_pending("a")
        world.model.calls.clear()
        report = world.tick()
        assert report.done == 1
        # Two rows written, and the three newer ones removed.
        assert report.written == {world.chunks: 5}
        assert world.backend.chunk_generations(world.chunks, ["a", "b"]) == {
            "a": gen(1),
            "b": gen(1),
        }
        assert world.backend.count_chunks(world.chunks) == 3
        assert len(world.state.pending) == 0
    finally:
        world.backend.close()


def taken_back(tmp_path, restored_chunks):
    """A world whose documents table was taken back: "a" is at generation
    1 with ``restored_chunks`` chunks to make, its chunks are the three of
    generation 3. Nothing was told to the vector side but the epoch."""
    world = World()
    world.backend = EmbeddedBackend(tmp_path / "db")
    restored = world.documents
    world.backend.ensure_table(restored)
    body = "" if restored_chunks == 0 else None
    world.write(world.doc("a", 1, chunks=restored_chunks or 1, body=body), tell=False)
    active = documents_table_name(SITE, seq=2)
    world.backend.ensure_table(active)
    world.documents = active
    world.write(world.doc("a", 3, chunks=3), tell=False)
    world.run()
    assert world.backend.chunk_generations(world.chunks, ["a"]) == {"a": gen(3)}
    world.documents = restored
    world.epoch = 2
    world.model.calls.clear()
    return world


@pytest.mark.parametrize("restored_chunks", [0, 1, 3, 5])
def test_rescan_after_taking_back_leaves_only_the_restored_chunks(
    tmp_path, restored_chunks
):
    world = taken_back(tmp_path, restored_chunks)
    try:
        reports = world.run()
        assert world.state.state == "ready"
        assert world.backend.count_chunks(world.chunks) == restored_chunks
        expected = {"a": gen(1)} if restored_chunks else {}
        assert world.backend.chunk_generations(world.chunks, ["a"]) == expected
        # What is reported is what happened: the rows written and the three
        # newer ones removed.
        total = sum(sum(report.written.values()) for report in reports)
        assert total == restored_chunks + 3
        assert sum(report.done for report in reports) == 1
    finally:
        world.backend.close()


@pytest.mark.parametrize("step", ["remove", "compare"])
def test_write_that_did_not_restore_the_chunks_is_not_counted(
    tmp_path, monkeypatch, step
):
    # The newer chunks cannot be removed, or are overlooked: the set is not
    # in the table as it should be. That is a failed write, not a done one,
    # and the document stays to be embedded.
    world = taken_back(tmp_path, 1)
    try:
        real = EmbeddedBackend._chunks_amiss
        calls = []

        def unwell(self, handle, items, bounds):
            calls.append(step)
            if step == "remove":
                raise RuntimeError("cannot compare, so cannot remove")
            # Overlooked where the chunks would be written anew (the first
            # look of a write); seen by the last look, which only reports.
            if len(calls) % 2:
                return [], 0
            return real(self, handle, items, bounds)

        monkeypatch.setattr(EmbeddedBackend, "_chunks_amiss", unwell)
        report = world.tick()
        assert report.done == 0
        assert report.failed == {"a": "chunk_write_failed"}
        assert report.written == {}
        # The scan moves on, as after any failed write, and the document
        # waits in the pending set: it is not taken as embedded.
        assert world.state.is_unreflected("a")
        assert dict(world.state.pending) == {"a": 1}
        assert world.backend.chunk_generations(world.chunks, ["a"]) != {"a": gen(1)}
        # Once the table can be written properly, the next ticks do it.
        monkeypatch.setattr(EmbeddedBackend, "_chunks_amiss", real)
        world.run()
        assert world.state.state == "ready"
        assert world.backend.chunk_generations(world.chunks, ["a"]) == {"a": gen(1)}
        assert world.backend.count_chunks(world.chunks) == 1
    finally:
        world.backend.close()


def test_document_written_while_its_chunks_are_restored_wins(tmp_path, monkeypatch):
    # The narrow overlap: the chunks ahead of the row are being removed
    # when another writer writes the document anew. The set is then of a
    # row that is no longer there: its rows go again, and it is reported
    # as not written.
    world = taken_back(tmp_path, 2)
    other = EmbeddedBackend(tmp_path / "db")
    try:
        real = EmbeddedBackend._chunks_amiss
        calls = []

        def overtaken(self, handle, items, bounds):
            found = real(self, handle, items, bounds)
            calls.append(found)
            if len(calls) == 1:
                # Seen that the chunks are ahead; not removed yet.
                result = other.apply(
                    world.documents,
                    WriteBatch(upserts=(world.doc("a", 5),), indexed_at=NOW),
                )
                assert result.rows_written == 1
            return found

        monkeypatch.setattr(EmbeddedBackend, "_chunks_amiss", overtaken)
        record = world.doc("a", 1, chunks=2)
        rows = tuple(
            ChunkRow("a", gen(1), index, index, index + 1, [1.0] * DIMENSION, PUBLIC)
            for index in range(2)
        )
        result = world.backend.replace_chunk_sets(
            world.chunks, world.documents, [ChunkSet("a", record.generation, rows)]
        )
        assert result.skipped_stale == ("a",)
        assert result.rows_written == 0
        # No chunk of the row that was replaced is left as if it were of
        # the document; the newer row is embedded by whoever wrote it.
        assert world.backend.chunk_generations(world.chunks, ["a"]) == {}
    finally:
        other.close()
        world.backend.close()
