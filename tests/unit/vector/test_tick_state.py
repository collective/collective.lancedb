"""Pending, failed, the building scan and the rescan, through whole ticks."""

from __future__ import annotations

import logging

import pytest

from collective.lancedb import reasons
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector.vectorize import epoch_of

from .conftest import World
from .conftest import body_of
from .conftest import gen

BLOCKERS = [
    reasons.VECTOR_DISABLED,
    reasons.VECTOR_NOT_INSTALLED,
    reasons.EMBEDDING_UNAVAILABLE,
]


def test_edit_then_acl_update_is_still_embedded(world: World) -> None:
    world.ready(world.doc("a"))
    world.write(world.doc("a", 2, body="new words here now"))
    world.write(world.acl("a", 3, "Editor"))
    world.tick()
    assert world.embedded_texts() == ["new words here now"]
    assert world.chunk_counts("Editor") == {"a": 1}


def test_pending_uid_is_embedded_even_with_same_generation(world: World) -> None:
    world.ready(world.doc("a"))
    # Pending, though its chunks carry the generation of its row.
    world.state.add_pending("a")
    assert world.generations() == {"a": gen(1)}
    report = world.tick()
    assert (report.done, report.skipped) == (1, 0)
    assert world.embed_sizes == [1]


def test_cursor_skips_same_generation_without_counting(world: World) -> None:
    documents = [world.doc(f"d{number:02d}") for number in range(20)]
    world.ready(*documents)
    # One document changed without the vector side noticing.
    world.write(world.doc("d05", 2), tell=False)
    world.state.missed = True
    report = world.tick()
    # The 19 documents that are up to date do not use up the tick.
    assert (report.done, report.skipped) == (1, 19)
    assert world.embed_sizes == [1]
    assert world.state.state == "ready"
    assert world.generations()["d05"] == gen(2)


@pytest.mark.parametrize("blocker", BLOCKERS[:2])
def test_delete_and_filter_update_reach_chunks_when_disabled(
    world: World, blocker: str
) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    world.blocker = blocker
    world.write(world.gone("a", 2), world.acl("b", 2, "Editor"))
    assert world.tick().unavailable == blocker
    # No model is needed for either.
    assert world.chunk_counts() == {"b": 1}
    assert world.chunk_counts("Editor") == {"b": 1}
    assert world.chunk_counts("Anonymous") == {}


def test_failed_filter_update_is_repaired_by_reembedding(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    update = world.backend.update_chunk_filters

    def broken(*args: object, **kw: object) -> int:
        raise RuntimeError("the chunks table is unwell")

    world.backend.update_chunk_filters = broken  # type: ignore[method-assign]
    world.write(world.acl("a", 2, "Editor"))
    assert world.state.missed
    # The old ACL is still on the chunks ...
    assert world.chunk_counts("Anonymous") == {"a": 1, "b": 1}
    world.backend.update_chunk_filters = update  # type: ignore[method-assign]
    reports = world.run()
    # ... until the rescan sees the older generation and embeds again.
    assert sum(report.done for report in reports) == 1
    assert world.chunk_counts("Editor") == {"a": 1}
    assert world.chunk_counts("Anonymous") == {"b": 1}
    assert world.state.state == "ready"
    assert not world.state.missed


def test_ready_when_cursor_reaches_end_even_with_pending(world: World) -> None:
    world.write(world.doc("a"), world.doc("b"), tell=False)
    world.tick()
    assert world.state.state == "ready"
    # An edit that cannot be embedded stays pending; the table still answers.
    world.write(world.doc("z", body="poison"))
    world.state.missed = True
    world.run()
    assert world.state.state == "ready"
    assert world.state.is_unreflected("z")


def test_building_with_pending_left_is_ready_at_the_end(world: World) -> None:
    world.write(*(world.doc(f"d{number}") for number in range(3)), tell=False)
    world.tick()
    world.state.missed = True
    world.write(*(world.doc(f"p{number:02d}", chunks=16) for number in range(12)))
    report = world.tick()
    # The scan reached the end while most of the pending documents wait.
    assert world.state.state == "ready"
    assert report.state_changed
    assert len(world.state.pending) > 0


def test_cursor_does_not_stop_on_failed_document(world: World) -> None:
    world.write(
        world.doc("a"),
        world.doc("b", body="poison in the body"),
        world.doc("c"),
        tell=False,
    )
    reports = world.run()
    assert world.state.state == "ready"
    assert world.chunk_counts() == {"a": 1, "c": 1}
    # The scan went past it in its first tick; it was then tried as pending.
    assert reports[0].failed == {"b": "embedding_failed"}
    assert dict(world.state.failed) == {"b": ("embedding_failed", 1, BODY_CONTRACT)}


def test_epoch_change_rescans_through_a_tick(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    # The documents table was put back: "a" has an older row again.
    world.backend.delete_chunks(world.chunks, ["a"])
    world.epoch = 2
    report = world.tick()
    assert report.state_changed
    assert (report.done, report.skipped) == (1, 1)
    assert world.chunk_counts() == {"a": 1, "b": 1}
    assert world.state.epoch_seen == 2
    assert world.state.state == "ready"


def test_rollback_rescans_chunks_against_the_restored_table(world: World) -> None:
    world.ready(world.doc("a", 5), world.doc("b"))
    # A rollback put back the table of before: its row of "a" is older than
    # the chunks, which stand for a body the table no longer has. The
    # rollback raised the writer's epoch in its own transaction.
    world.backend.delete_rows(world.documents, ["a"])
    world.write(world.doc("a", 3, body="the older body"), tell=False)
    assert not world.tick().progressed  # nothing noticed without the signal
    assert world.generations()["a"] == gen(5)
    world.epoch = 2
    first = world.tick()
    # The next tick sees the other epoch and compares everything again.
    assert first.state_changed
    assert (first.done, first.skipped) == (1, 1)
    assert world.state.epoch_seen == 2
    assert not world.state.missed
    assert world.generations() == {"a": gen(3), "b": gen(1)}
    assert world.embedded_texts() == ["the older body"]
    assert world.state.state == "ready"
    # Seen once: the same epoch does not start another comparison.
    assert not world.tick().progressed


def test_raised_writer_epoch_starts_a_rescan_in_the_next_tick(world: World) -> None:
    # The epoch the tick gets is the writer state's own.
    writer = WriterState()
    world.epoch = epoch_of(writer)
    world.ready(world.doc("a"), world.doc("b"))
    assert world.state.epoch_seen == writer.epoch == 0
    # A rollback (or a recovery after lost versions) raises it, in its own
    # transaction; nothing on the vector side is called.
    writer.bump_epoch()
    assert not world.state.missed
    world.epoch = epoch_of(writer)
    report = world.tick()
    assert report.state_changed and report.cursor_moved
    assert report.skipped == 2
    assert world.state.epoch_seen == 1
    assert world.state.state == "ready"


def test_epoch_of_a_site_without_writer_state_is_unknown() -> None:
    assert epoch_of(None) is None
    writer = WriterState()
    assert epoch_of(writer) == 0
    writer.bump_epoch()
    writer.bump_epoch()
    assert epoch_of(writer) == 2


def test_epoch_is_noted_when_vector_search_is_enabled(world: World) -> None:
    world.write(world.doc("a"), tell=False)
    world.epoch = 7
    world.tick()
    assert world.state.epoch_seen == 7
    # Not a change: the table was just built against this very epoch.
    assert not world.tick().progressed


# -- a body written while nothing can be embedded ---------------------------


@pytest.mark.parametrize("blocker", BLOCKERS)
def test_body_edit_then_acl_update_while_blocked(world: World, blocker: str) -> None:
    world.ready(world.doc("a", 1, body="body A one two"))
    world.blocker = blocker
    world.write(world.doc("a", 2, body="body B three four"))
    world.write(world.acl("a", 3, "Editor"))
    assert world.tick().unavailable == blocker
    # The generations would agree now; only the pending set knows better.
    assert dict(world.state.pending) == {"a": 0}
    world.blocker = None
    world.tick()
    assert world.embedded_texts() == ["body B three four"]
    (hit,) = world.hits("Editor")
    assert (hit.generation, hit.source_start, hit.source_end) == (gen(3), 0, 17)
    assert world.hits("Anonymous") == []
    assert len(world.state.pending) == 0


def test_no_old_wide_acl_chunk_remains_for_unreflected_uid(world: World) -> None:
    world.ready(world.doc("a", 1, acl=("Anonymous",)))
    world.blocker = reasons.VECTOR_DISABLED
    world.write(world.doc("a", 2, body="now a private text", acl=("Manager",)))
    # The chunk of the old, public body is still there, as before the edit.
    assert world.chunk_counts("Anonymous") == {"a": 1}
    world.write(world.acl("a", 3, "Manager"))
    # After an ACL update nothing of the unreflected document is left.
    assert world.chunk_counts() == {}


def test_deleted_chunks_come_back_with_new_filters_after_embedding(
    world: World,
) -> None:
    world.ready(world.doc("a", chunks=2))
    world.blocker = reasons.VECTOR_DISABLED
    world.write(world.doc("a", 2, chunks=3))
    world.write(world.acl("a", 3, "Editor"))
    assert world.chunk_counts() == {}
    world.blocker = None
    world.tick()
    assert world.chunk_counts("Editor") == {"a": 3}
    assert world.chunk_counts("Anonymous") == {}
    assert world.generations() == {"a": gen(3)}


def test_failed_uid_is_not_skipped_by_cursor_after_acl_update(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    world.write(world.doc("a", 2, body="poison"))
    world.run()
    assert dict(world.state.failed) == {"a": ("embedding_failed", 2, BODY_CONTRACT)}
    world.write(world.acl("a", 3, "Editor"))
    world.state.missed = True
    calls = len(world.embed_sizes)
    report = world.tick()
    # Not counted as up to date, and not tried again by the scan.
    assert (report.done, report.skipped) == (0, 1)
    assert report.failed == {}
    assert len(world.embed_sizes) == calls
    assert dict(world.state.failed) == {"a": ("embedding_failed", 2, BODY_CONTRACT)}
    assert world.chunk_counts() == {"b": 1}
    assert world.state.state == "ready"
    # A retry embeds it (here with a body that can be embedded).
    world.write(world.doc("a", 4, body="fine again"))
    world.tick()
    assert world.chunk_counts() == {"a": 1, "b": 1}


def test_cursor_skips_only_when_not_pending_and_not_failed(world: World) -> None:
    world.ready(world.doc("a"), world.doc("b"), world.doc("c"))
    world.state.add_pending("b")
    world.lease = False  # so that the pending document stays pending
    world.state.missed = True
    report = world.tick()
    assert report.skipped == 0
    world.lease = True
    report = world.tick()
    # "b" has chunks of the row's generation, and is embedded all the same.
    assert (report.done, report.skipped) == (1, 2)


def test_skipped_stale_keeps_uid_pending(world: World) -> None:
    world.ready()
    world.write(world.doc("a", 1))

    def edited_meanwhile() -> None:
        # Written again while its old body was being embedded.
        world.write(world.doc("a", 2, body="the newer body"))

    world.after_call[1] = edited_meanwhile
    report = world.tick()
    assert report.done == 0
    assert world.chunk_counts() == {}
    assert dict(world.state.pending) == {"a": 0}
    world.tick()
    assert world.generations() == {"a": gen(2)}


@pytest.mark.parametrize("blocker", BLOCKERS)
def test_enabling_again_does_not_restart_cursor(world: World, blocker: str) -> None:
    world.ready(*(world.doc(f"d{number}") for number in range(5)))
    world.blocker = blocker
    world.write(world.doc("d2", 2))
    world.tick()
    world.blocker = None
    report = world.tick()
    # Only the backlog: the table stays ready and is not scanned again.
    assert (report.done, report.skipped) == (1, 0)
    assert not report.state_changed
    assert not report.cursor_moved
    assert world.state.state == "ready"
    assert world.embed_sizes == [1]


def test_truncated_documents_are_counted(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(257)), world.doc("small"))
    world.run()
    assert world.state.truncated_docs == 1
    assert world.chunk_counts() == {"big": 256, "small": 1}


CUT_LOGGER = "collective.lancedb.vector.vectorize"


def cut_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == CUT_LOGGER and "was cut at" in record.getMessage()
    ]


def test_a_cut_document_is_logged_with_its_uid(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.ready()
    body = body_of(257, word="kumquats")
    world.write(world.doc("big", body=body), world.doc("small"))
    with caplog.at_level(logging.INFO, logger=CUT_LOGGER):
        world.run()
    lines = cut_lines(caplog)
    assert [record.levelno for record in lines] == [logging.INFO]
    message = lines[0].getMessage()
    assert "big" in message and "256" in message
    assert "small" not in message
    # Nothing of the text itself.
    assert "kumquats" not in message


def test_a_cut_document_not_written_is_not_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.ready()
    world.backend.fail_replace = {"big"}
    world.write(world.doc("big", body=body_of(257)))
    with caplog.at_level(logging.INFO, logger=CUT_LOGGER):
        world.tick()
    assert cut_lines(caplog) == []
    assert world.state.truncated_docs == 0


def test_a_cut_document_written_again_meanwhile_is_not_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.ready()
    world.write(world.doc("big", 1, body=body_of(257)))

    def edited_meanwhile() -> None:
        world.write(world.doc("big", 2, body="the newer body"))

    world.after_call[1] = edited_meanwhile
    with caplog.at_level(logging.INFO, logger=CUT_LOGGER):
        world.tick()
    assert cut_lines(caplog) == []
