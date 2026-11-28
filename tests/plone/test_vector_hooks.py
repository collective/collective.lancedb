"""The worker's seams to vector search, with real Plone content.

The vectorize module is a stand-in here (tests/vectorize_stand_in.py): these
tests check what the Plone session hands to it and what it does with the
answer, not the embedding.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
import transaction
from tests.plone.test_rebuild_worker import Rig
from tests.plone.test_rebuild_worker import rig  # noqa: F401
from tests.plone.test_worker_plone import backend  # noqa: F401
from tests.plone.test_worker_plone import portal  # noqa: F401
from tests.plone.test_worker_plone import worker  # noqa: F401
from tests.vectorize_stand_in import StandIn

from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.indexing import plone as plone_session
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.maintenance import manifest
from collective.lancedb.site import site_id_of
from collective.lancedb.vector.vectorize import VectorizeReport
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def settle(worker: IndexWorker) -> None:  # noqa: F811
    """Tick until nothing is left (the site's build and edits)."""
    for _ in range(100):
        if not worker.tick():
            return
    raise AssertionError("the worker did not settle")


@pytest.fixture
def vectorize(monkeypatch: pytest.MonkeyPatch) -> StandIn:
    stand_in = StandIn()
    monkeypatch.setattr(plone_session, "_vectorize", lambda: stand_in)
    return stand_in


def test_after_apply_gets_the_site_and_the_written_document(
    portal: Any,  # noqa: F811
    worker: IndexWorker,  # noqa: F811
    vectorize: StandIn,
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    assert worker.tick()
    ((site, _batch, result),) = [
        call for call in vectorize.applied if any(r.uid == uid for r in call[1].upserts)
    ]
    assert site.getPhysicalPath() == portal.getPhysicalPath()
    assert result.rows_written >= 1


def test_after_commit_ticks_vectorize_with_the_worker_callables(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.ticks.clear()
    rig.tick()
    (call,) = vectorize.ticks
    assert call["site"].getPhysicalPath() == rig.portal.getPhysicalPath()
    assert {"now", "clock", "lease_ok", "keepalive"} <= set(call)
    assert call["lease_ok"]() is True
    with call["keepalive"]() as keep:
        assert keep.may_continue()


def test_after_commit_is_progress_when_vector_progressed(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    assert rig.worker.tick() is False  # settled: nothing to do
    vectorize.report = VectorizeReport(done=1, skipped=0, failed={}, unavailable=None)
    assert rig.worker.tick() is True


def test_after_commit_is_not_progress_when_vector_is_unavailable(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    # Even with a state change in the same tick: embedding is unavailable,
    # so the worker waits instead of looping.
    vectorize.report = VectorizeReport(
        done=0,
        skipped=0,
        failed={},
        unavailable="embedding_unavailable",
        state_changed=True,
    )
    assert rig.worker.tick() is False


def test_after_commit_hands_the_chunk_rows_to_maintenance(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    chunks = chunks_table_name(site_id_of(rig.portal))
    rig.backend.ensure_chunks_table(chunks, 4)
    rig.worker.upkeep.seed(chunks, 0, now=time.time())
    vectorize.report = VectorizeReport(
        done=1,
        skipped=0,
        failed={},
        unavailable=None,
        written={chunks: 10_000_000},
    )
    maintained: list[Any] = []
    original = rig.backend.maintain

    def maintain(table: Any, policy: Any, **kwargs: Any) -> Any:
        maintained.append(table)
        return original(table, policy, **kwargs)

    rig.backend.maintain = maintain  # type: ignore[method-assign]
    rig.tick()
    assert chunks in maintained


def test_held_site_still_ticks_vectorize(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    # Not held back on the worker's side: tick itself does nothing while
    # writes are held.
    rig.start()
    assert manifest.writes_held(rig.portal) == "rebuild"
    vectorize.ticks.clear()
    rig.tick()
    assert vectorize.ticks


def ask(rig: Rig, action: str) -> None:  # noqa: F811
    from collective.lancedb.maintenance import requests

    requests.request(rig.portal, action, now=time.time())
    transaction.commit()


def result_of(rig: Rig, action: str) -> Any:  # noqa: F811
    from collective.lancedb.maintenance import requests

    transaction.begin()
    return requests.results(rig.portal).get(action)


def test_vector_rebuild_request_runs_the_first_step_and_records_it(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    ask(rig, "vector_rebuild")
    rig.tick()
    assert [s.getPhysicalPath() for s in vectorize.rebuilds] == [
        rig.portal.getPhysicalPath()
    ]
    result = result_of(rig, "vector_rebuild")
    assert (result["ok"], result["detail"]) == (True, "scheduled")
    rig.tick()
    assert len(vectorize.rebuilds) == 1  # taken once


def test_refused_vector_rebuild_records_the_reason(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.rebuild_answer = (False, "embedding_unavailable")
    ask(rig, "vector_rebuild")
    rig.tick()
    result = result_of(rig, "vector_rebuild")
    assert (result["ok"], result["detail"]) == (False, "embedding_unavailable")


def test_first_step_comes_before_the_tick(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    order: list[str] = []
    answer = vectorize.rebuild_answer

    def rebuild(site: Any) -> tuple[bool, str]:
        order.append("request_rebuild")
        return answer

    vectorize.request_rebuild = rebuild  # type: ignore[method-assign]
    vectorize.on_tick = lambda site, _backend, **kwargs: order.append("tick")
    ask(rig, "vector_rebuild")
    rig.tick()
    assert order[:2] == ["request_rebuild", "tick"]


def test_vector_rebuild_with_the_real_module_records_a_result(rig: Rig) -> None:  # noqa: F811
    # No stand-in: whatever blocks it here (no vector record on the site,
    # no extra, no threads, switched off) is recorded as the reason, or it
    # is scheduled.
    ask(rig, "vector_rebuild")
    rig.tick()
    result = result_of(rig, "vector_rebuild")
    assert result is not None
    assert (result["ok"], result["detail"]) in {
        (True, "scheduled"),
        (False, "vector_not_installed"),
        (False, "vector_disabled"),
        (False, "embedding_unavailable"),
        (False, "no_record"),
    }


def test_real_vectorize_takes_writes_without_error(rig: Rig) -> None:  # noqa: F811
    # The real module, on a site that never had vector search: the hooks
    # run on every write and every tick, and fail nothing.
    api.content.create(container=rig.portal, type="Document", id="extra", title="X")
    transaction.commit()
    rig.settle()
    status = rig.worker.status()
    assert status.last_error is None
    assert status.rows_written > 0


def test_second_step_result_from_the_tick_is_recorded(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.report = VectorizeReport(
        done=0,
        skipped=0,
        failed={},
        unavailable=None,
        state_changed=True,
        rebuild_step=(True, "done"),
    )
    assert rig.worker.tick() is True
    result = result_of(rig, "vector_rebuild")
    assert (result["ok"], result["detail"]) == (True, "done")


def test_waiting_second_step_is_recorded_without_hurrying_the_worker(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.report = VectorizeReport(
        done=0,
        skipped=0,
        failed={},
        unavailable="embedding_unavailable",
        rebuild_step=(False, "embedding_unavailable"),
    )
    assert rig.worker.tick() is False
    result = result_of(rig, "vector_rebuild")
    assert (result["ok"], result["detail"]) == (False, "embedding_unavailable")


def test_no_second_step_result_records_nothing(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    rig.tick()
    assert result_of(rig, "vector_rebuild") is None


def test_failed_after_apply_marks_the_chunks_missed(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    error = ValueError("a bug in after_apply")
    vectorize.apply_error = error
    api.content.create(container=rig.portal, type="Document", id="extra", title="X")
    transaction.commit()
    rig.settle()  # the keyword writes went on
    assert vectorize.missed
    assert all(site.getId() == rig.portal.getId() for site, _ in vectorize.missed)
    assert {e for _, e in vectorize.missed} == {error}
    # With the batch that failed, not only the error.
    assert all(
        batch is not None and result is not None
        for batch, result in vectorize.missed_batches
    )
    assert rig.worker.status().last_error == "ValueError"


def test_chunk_rows_after_apply_wrote_reach_maintenance(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ACL-only updates one at a time: no embedding, so nothing but
    # after_apply's own writes tells that the chunks table needs upkeep.
    from collective.lancedb.indexing.plone import PloneSession
    from collective.lancedb.indexing.upkeep import UpkeepSettings

    chunks = chunks_table_name(site_id_of(rig.portal))
    rig.backend.ensure_chunks_table(chunks, 4)
    monkeypatch.setattr(
        PloneSession, "upkeep_settings", lambda self: UpkeepSettings(optimize_writes=3)
    )
    vectorize.apply_written = {chunks: 1}
    maintained: list[Any] = []
    original = rig.backend.maintain

    def maintain(table: Any, policy: Any, **kwargs: Any) -> Any:
        maintained.append(table)
        return original(table, policy, **kwargs)

    rig.backend.maintain = maintain  # type: ignore[method-assign]
    for _ in range(4):
        transaction.begin()
        rig.portal["doc1"].reindexObjectSecurity()
        transaction.commit()
        rig.tick()
    assert chunks in maintained


def test_vector_index_request_runs_and_records_once(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    ask(rig, "vector_index")
    rig.tick()
    assert len(vectorize.index_builds) == 1
    result = result_of(rig, "vector_index")
    assert (result["ok"], result["detail"]) == (True, "created")
    rig.tick()
    assert len(vectorize.index_builds) == 1  # taken once


def test_the_index_is_marked_while_it_is_made_and_cleared_with_its_result(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.order = []
    ask(rig, "vector_index")
    rig.tick()
    assert vectorize.order == [
        "mark_index_building",
        "build_vector_index",
        "clear_index_building",
    ]


def test_taking_the_lease_clears_a_mark_left_behind(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    from collective.lancedb.indexing.plone import PloneSiteSource

    with PloneSiteSource().open(rig.portal._p_jar, site_id_of(rig.portal)) as session:
        session.after_lease_taken()
    assert vectorize.index_marks == [("clear", rig.portal)]


def test_no_mark_without_a_request_to_make_the_index(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    rig.tick()
    vectorize.order = []
    ask(rig, "optimize")
    rig.tick()
    assert "mark_index_building" not in vectorize.order


def test_a_vector_index_not_made_is_recorded_as_not_ok(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    vectorize.index_answer = "below_threshold"
    ask(rig, "vector_index")
    rig.tick()
    result = result_of(rig, "vector_index")
    assert (result["ok"], result["detail"]) == (False, "below_threshold")


def test_the_rebuild_comes_first_and_no_embedding_follows_the_index(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
) -> None:
    from collective.lancedb.maintenance import requests

    vectorize.order = []
    requests.request(rig.portal, "vector_index", now=time.time())
    requests.request(rig.portal, "vector_rebuild", now=time.time())
    transaction.commit()
    rig.tick()
    # Asked in the same tick: the rebuild is recorded first and holds the
    # index back; nothing writes the chunks table after the index's step.
    steps = [step for step in vectorize.order if "index_building" not in step]
    assert steps == ["request_rebuild", "build_vector_index"]
    # The mark goes with the result, also when the index was not made.
    assert vectorize.order[-1] == "clear_index_building"
    assert result_of(rig, "vector_index")["detail"] == "skipped_rebuilding"
    assert result_of(rig, "vector_rebuild")["detail"] == "scheduled"
    vectorize.order = []
    rig.tick()
    assert vectorize.order == ["tick"]


# -- the session's steps after a keepalive gave up -----------------------------


@pytest.fixture
def first_keepalive_gives_up(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The first long step of the tick outlives its keepalive's limit: the
    keepalive says so when the step ends. Records each keepalive opened."""
    from contextlib import contextmanager

    from collective.lancedb.indexing import lease

    opened: list[str] = []

    @contextmanager
    def keepalive(*args: Any, **kwargs: Any) -> Any:
        keep = lease.KeepAlive()
        opened.append("keepalive")
        yield keep
        if len(opened) == 1:
            keep._exceeded.set()

    monkeypatch.setattr(lease, "lease_keepalive", keepalive)
    return opened


def test_no_step_of_the_session_follows_a_keepalive_that_gave_up(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
    first_keepalive_gives_up: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.maintenance import requests

    # drop_unused keeps the lease alive while it drops tables.
    monkeypatch.setattr(manifest, "unused_tables", lambda site, _backend: [])
    vectorize.order = []
    requests.request(rig.portal, "drop_unused", now=time.time())
    requests.request(rig.portal, "vector_rebuild", now=time.time())
    requests.request(rig.portal, "vector_index", now=time.time())
    transaction.commit()
    rig.tick()
    # The steps after it neither ran nor opened a keepalive; the requests
    # taken say they were not run, and the index's mark goes with its result.
    assert vectorize.order == ["mark_index_building", "clear_index_building"]
    assert first_keepalive_gives_up == ["keepalive"]
    assert result_of(rig, "vector_rebuild")["detail"] == "interrupted"
    assert result_of(rig, "vector_index")["detail"] == "interrupted"


def test_embedding_does_not_follow_a_keepalive_that_gave_up(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
    first_keepalive_gives_up: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest, "unused_tables", lambda site, _backend: [])
    ask(rig, "drop_unused")
    vectorize.order = []
    rig.tick()
    assert "tick" not in vectorize.order
    # The next tick, under the lease taken again, embeds.
    rig.tick()
    assert "tick" in vectorize.order


def test_the_steps_of_the_session_run_while_the_lease_is_kept(
    rig: Rig,  # noqa: F811
    vectorize: StandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.maintenance import requests

    monkeypatch.setattr(manifest, "unused_tables", lambda site, _backend: [])
    vectorize.order = []
    requests.request(rig.portal, "drop_unused", now=time.time())
    requests.request(rig.portal, "vector_index", now=time.time())
    transaction.commit()
    rig.tick()
    assert vectorize.order == [
        "mark_index_building",
        "build_vector_index",
        "clear_index_building",
    ]
    assert result_of(rig, "drop_unused")["detail"] == "done"
    assert result_of(rig, "vector_index")["detail"] == "created"
    vectorize.order = []
    rig.tick()
    assert vectorize.order == ["tick"]
