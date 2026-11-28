"""``truncated_docs`` is the number of documents whose chunks are cut at the
chunk limit now: kept in the site's record as a map of each such uid to
the body version that was cut."""

from __future__ import annotations

from typing import Any

import pytest
from BTrees.OOBTree import OOBTree

from collective.lancedb.vector.state import TRUNCATED
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.vectorize import finish_rebuild
from collective.lancedb.vector.vectorize import schedule_rebuild

from .conftest import World
from .conftest import body_of
from .conftest import gen

BIG = 257


def rebuild(world: World) -> None:
    assert schedule_rebuild(world.state, None) == (True, "scheduled")
    assert finish_rebuild(world.context(), world.backend, lease_ok=lambda: True)
    world.run()


def test_a_cut_document_counts_once(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)), world.doc("small"))
    world.run()
    assert world.state.truncated_docs == 1
    assert world.state.truncated_uids() == ["big"]
    # Embedded again with the same cut: still one document.
    world.write(world.doc("big", 2, body=body_of(BIG + 1)))
    world.run()
    assert world.state.truncated_docs == 1


def test_a_document_embedded_again_without_a_cut_leaves_the_count(
    world: World,
) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.write(world.doc("big", 2, body=body_of(3)))
    world.run()
    assert world.chunk_counts() == {"big": 3}
    assert world.state.truncated_docs == 0


def test_a_deleted_document_leaves_the_count(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.write(world.gone("big", 2))
    world.run()
    assert world.state.truncated_docs == 0


def test_chunks_removed_for_a_new_permission_leave_the_count(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.backend.fail_replace = {"big"}
    world.write(world.doc("big", 2, body=body_of(BIG)))
    world.tick()
    assert world.state.is_unreflected("big")
    # The old cut chunks go with the permission update.
    world.write(world.acl("big", 3, "Editor"))
    assert world.chunk_counts() == {}
    assert world.state.truncated_docs == 0


def test_building_the_vectors_again_starts_from_none(world: World) -> None:
    world.ready()
    world.write(world.doc("big", body=body_of(BIG)))
    world.run()
    world.state.schedule_reset()
    assert world.state.truncated_docs == 0


def test_a_cut_document_is_counted_again_after_a_rebuild(world: World) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    rebuild(world)
    assert world.state.truncated_docs == 1


def test_a_document_that_is_not_cut_is_not_kept(world: World) -> None:
    world.ready(world.doc("a", chunks=256), world.doc("b"))
    assert world.chunk_counts() == {"a": 256, "b": 1}
    assert world.state.truncated_docs == 0


def old_record(world: World) -> None:
    """A record made before the uids were kept: a running count instead."""
    del world.state._record[TRUNCATED]
    world.state._record["truncated_docs"] = 5


def test_an_old_record_shows_no_count_and_its_tick_works(world: World) -> None:
    world.ready()
    old_record(world)
    world.write(world.doc("big", body=body_of(BIG)), world.doc("small"))
    world.run()
    assert world.chunk_counts() == {"big": 256, "small": 1}
    # Not counted yet: the old total is not the number cut now.
    assert world.state.truncated_docs is None
    assert world.state.truncated_uids() == []


def test_an_old_record_counts_after_the_vectors_are_built_again(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)))
    old_record(world)
    rebuild(world)
    assert world.state.truncated_docs == 1
    assert "truncated_docs" not in world.state._record


def test_a_first_build_counts_from_nothing() -> None:
    from collective.lancedb.vector.state import new_record

    record = new_record()
    del record[TRUNCATED]
    state = VectorState(record)
    assert state.truncated_docs is None
    # The first build of an old site's absent table starts keeping them.
    state.start_building(World().contract, epoch=1)
    assert state.truncated_docs == 0


# -- the scan brings the uids in line with the chunks ------------------------------


def snapshot(world: World) -> dict[str, Any]:
    """The record as the last commit left it."""
    return {
        key: type(value)(value) if hasattr(value, "keys") else value
        for key, value in world.state._record.items()
    }


def abort(world: World, before: dict[str, Any]) -> None:
    """The ZODB transaction of a tick is lost; LanceDB keeps its writes."""
    record = world.state._record
    record.clear()
    record.update(before)


def tick_until(world: World, done: Any) -> dict[str, Any]:
    """Tick until ``done()``; the record as it was before that tick."""
    for _ in range(50):
        before = snapshot(world)
        world.tick()
        if done():
            return before
    raise AssertionError("never done")


def test_a_cut_noted_in_a_lost_transaction_is_found_by_the_next_scan(
    world: World,
) -> None:
    long = body_of(BIG, word="kumquats")
    world.write(world.doc("big", body=long), world.doc("small"), tell=False)
    before = tick_until(world, lambda: "big" in world.chunk_counts())
    assert world.state.truncated_docs == 1
    abort(world, before)
    assert world.state.truncated_docs == 0
    # Not pending: the scan finds its chunks whole and does not embed it.
    assert not world.state.is_unreflected("big")
    world.model.calls.clear()
    world.run()
    assert world.state.state == "ready"
    assert world.state.truncated_docs == 1
    # Its text was not embedded again.
    assert not any(
        "kumquats" in text for _, texts in world.model.calls for text in texts
    )


def test_a_removal_noted_in_a_lost_transaction_is_found_by_the_next_scan(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    assert world.state.truncated_docs == 1
    # The row went without the vector side being told: its chunks are
    # orphans for the next comparison.
    world.write(world.gone("big", 2), tell=False)
    world.state.missed = True
    before = tick_until(world, lambda: "big" not in world.chunk_counts())
    abort(world, before)
    assert world.state.truncated_docs == 1
    world.run()
    assert world.chunk_counts() == {"small": 1}
    assert world.state.truncated_docs == 0


def test_a_failed_removal_beside_a_keyword_write_is_put_right_by_the_scan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))

    def refuse(table: Any, uids: Any) -> int:
        raise RuntimeError("the chunks table refused the removal")

    with monkeypatch.context() as patch:
        patch.setattr(world.backend, "delete_chunks", refuse)
        world.write(world.gone("big", 2))
    # Noted before the removal, which failed: a comparison is asked for.
    assert world.state.truncated_docs == 0
    assert world.state.missed
    assert "big" in world.chunk_counts()
    world.run()
    assert world.chunk_counts() == {"small": 1}
    assert world.state.truncated_docs == 0


def splits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from collective.lancedb.vector import vectorize

    bodies: list[str] = []
    real = vectorize.split

    def split(body: str, provider: Any) -> Any:
        bodies.append(body)
        return real(body, provider)

    monkeypatch.setattr(vectorize, "split", split)
    return bodies


def test_a_document_of_exactly_the_limit_is_not_counted_by_the_scan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exact = body_of(256)
    world.ready(world.doc("exact", body=exact))
    bodies = splits(monkeypatch)
    world.state.missed = True
    world.run()
    # Its body tells: cut into 256 chunks, nothing left over.
    assert bodies == [exact]
    assert world.state.truncated_docs == 0


def test_a_document_kept_as_cut_is_not_read_again_by_the_scan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    bodies = splits(monkeypatch)
    world.state.missed = True
    world.run()
    assert bodies == []
    assert world.state.truncated_docs == 1


class Counted(OOBTree):  # type: ignore[misc]
    """Counts the changes made to it."""

    changes = 0

    def __setitem__(self, key: Any, value: Any) -> None:
        type(self).changes += 1
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        type(self).changes += 1
        super().__delitem__(key)


def test_the_scan_writes_the_uids_only_when_they_differ(world: World) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    world.state._record[TRUNCATED] = Counted(world.state._record[TRUNCATED])
    Counted.changes = 0
    world.state.missed = True
    world.run()
    # The same body embedded again, cut the same way.
    world.state.add_pending("big")
    world.run()
    assert world.state.truncated_docs == 1
    assert Counted.changes == 0


def test_a_uid_kept_as_cut_with_fewer_chunks_is_let_go_by_the_scan(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    # As if embedding it again without a cut was noted in a lost transaction.
    world.state.note_cut("small", truncated=True, body_version=1)
    assert world.state.truncated_docs == 2
    world.state.missed = True
    world.run()
    assert world.state.truncated_uids() == ["big"]


def rewrite_by_the_scan(world: World, body: str) -> dict[str, Any]:
    """Write a new body for "big" that only the scan finds (as a table taken
    back would), and tick until its chunks are written; the record as it
    was before that tick."""
    world.write(world.doc("big", 2, body=body), tell=False)
    world.state.missed = True
    return tick_until(world, lambda: world.generations().get("big") == gen(2))


def test_a_cut_body_rewritten_to_exactly_the_limit_is_let_go_after_a_loss(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(BIG)), world.doc("small"))
    assert world.state.truncated_docs == 1
    before = rewrite_by_the_scan(world, body_of(256, word="limes"))
    assert world.state.truncated_docs == 0
    abort(world, before)
    # The cut of the first body is kept; the chunks are the second body's.
    assert world.state.truncated_docs == 1
    world.run()
    assert world.chunk_counts() == {"big": 256, "small": 1}
    assert world.state.truncated_docs == 0


def test_a_body_of_exactly_the_limit_rewritten_cut_is_counted_after_a_loss(
    world: World,
) -> None:
    world.ready(world.doc("big", body=body_of(256)), world.doc("small"))
    assert world.state.truncated_docs == 0
    before = rewrite_by_the_scan(world, body_of(BIG, word="limes"))
    assert world.state.truncated_docs == 1
    abort(world, before)
    assert world.state.truncated_docs == 0
    world.run()
    assert world.state.truncated_docs == 1
    assert world.state.cut_body("big", 2)


def test_the_uids_of_a_stretch_are_read_within_it() -> None:
    from collective.lancedb.vector.state import new_record

    state = VectorState(new_record())
    for uid in ("a", "c", "e", "g"):
        state.note_cut(uid, truncated=True, body_version=1)
    assert state.truncated_between("a", "e") == ["c", "e"]
    assert state.truncated_between("", "c") == ["a", "c"]
    assert state.truncated_between("c", None) == ["e", "g"]
