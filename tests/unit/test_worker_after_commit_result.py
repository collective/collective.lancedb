"""What ``after_commit`` returns (spec 02 section 15, Phase 4).

``AfterCommitResult.did`` says whether the worker goes on without waiting;
``written`` counts the rows written per table (the chunks table), which the
worker adds to its maintenance schedule once the transaction committed.
"""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401
from tests.unit.test_worker_upkeep import CountingBackend
from tests.unit.test_worker_upkeep import counting  # noqa: F401

from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.upkeep import UpkeepSchedule
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.indexing.worker import AfterCommitResult

CHUNKS = chunks_table_name("/a")


def schedule(world: World) -> UpkeepSchedule:  # noqa: F811
    upkeep = UpkeepSchedule(UpkeepSettings(optimize_rows=5, optimize_max_age=3600))
    # Seeded as after a start, so that the rows below are counted.
    upkeep.seed(CHUNKS, 0, now=world.clock())
    return upkeep


def writes_chunks(rows: int) -> Any:
    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> Any:
        if session.site_id != "/a":
            return AfterCommitResult()
        return AfterCommitResult(did=True, written={CHUNKS: rows})

    return after


def test_after_commit_result_written_reaches_upkeep_only_after_commit(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    counting.ensure_chunks_table(CHUNKS, 4)
    upkeep = schedule(world)
    world.sites.after = writes_chunks(5)
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")  # one documents row: not due
    worker.tick()
    assert counting.maintained == [CHUNKS]
    assert documents_table_name("/a") not in counting.maintained


def test_conflict_in_after_commit_counts_no_chunk_rows(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    counting.ensure_chunks_table(CHUNKS, 4)
    upkeep = schedule(world)

    def conflicting(session: Any, backend: Any, state: Any, **kwargs: Any) -> Any:
        if session.site_id != "/a":
            return AfterCommitResult()
        session.site["mark"] = 1
        # Another transaction changes the same object first: the worker's
        # commit of this transaction fails.
        with world.edit() as sites:
            sites["/a"]["mark"] = 2
        return AfterCommitResult(did=True, written={CHUNKS: 5})

    world.sites.after = conflicting
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    assert worker.status().after_commit_conflicts == 1
    assert CHUNKS not in counting.maintained
    assert not upkeep.due(CHUNKS, now=world.clock())


def test_bool_from_after_commit_is_still_accepted(world: World) -> None:  # noqa: F811
    world.sites.after = lambda session, backend, state, **kwargs: True
    worker = world.worker()
    worker.tick()
    assert worker.tick() is True


def test_result_without_did_waits(world: World) -> None:  # noqa: F811
    world.sites.after = lambda session, backend, state, **kwargs: AfterCommitResult(
        did=False, written={}
    )
    worker = world.worker()
    worker.tick()
    assert worker.tick() is False


def test_result_did_skips_the_wait(world: World) -> None:  # noqa: F811
    world.sites.after = lambda session, backend, state, **kwargs: AfterCommitResult(
        did=True
    )
    worker = world.worker()
    worker.tick()
    assert worker.tick() is True


def test_maintaining_the_chunks_table_keeps_the_published_documents_version(
    world: World,  # noqa: F811
    counting: CountingBackend,  # noqa: F811
) -> None:
    # WriterState holds the documents table's version that readers follow;
    # the chunks table is refreshed by interval only (spec 09 6.5).
    counting.ensure_chunks_table(CHUNKS, 4)
    upkeep = schedule(world)
    world.sites.after = writes_chunks(5)
    worker = world.worker(upkeep=upkeep)
    world.save("/a", "u1")
    worker.tick()
    assert counting.maintained == [CHUNKS]
    published = world.read("/a")["state"].published()
    assert published is not None
    assert published.table == documents_table_name("/a")
    assert published.version == counting.version(documents_table_name("/a"))
