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
    # writes are held (spec 02 r1.34 section 15).
    rig.start()
    assert manifest.writes_held(rig.portal) == "rebuild"
    vectorize.ticks.clear()
    rig.tick()
    assert vectorize.ticks
