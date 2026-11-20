"""The end of a whole build asks vector search to compare its chunks with
the rows again, in the transaction that ends the build (spec 08 5.3,
spec 09 6.3): what the build's end deleted reaches the chunks even when
the transaction of the chunks' own deletion was lost."""

from __future__ import annotations

import time
from typing import Any

import pytest
import transaction
from tests.plone.vector.test_worker_to_rest import Flow
from tests.plone.vector.test_worker_to_rest import flow  # noqa: F401
from tests.plone.vector.test_worker_to_rest import until_ready
from tests.plone.vector.test_worker_to_rest import world  # noqa: F401

pytestmark = pytest.mark.plone


def whole_build(flow: Flow) -> None:  # noqa: F811
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.maintenance import actions

    actions.run(flow.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(80):
        flow.tick()
        if get_outbox(flow.portal).build_progress() is None:
            return
    raise AssertionError("the build did not end")


def test_the_request_survives_a_lost_after_commit(flow: Flow) -> None:  # noqa: F811
    """Asked in the transaction that ends the build: when the transaction
    after it (where vector search runs) is lost, the request is not."""
    from ZODB.POSException import ConflictError

    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.vector import vectorize

    until_ready(flow)
    real = vectorize.tick
    lost: list[str] = []

    def loses_once(site: Any, *args: Any, **kwargs: Any) -> Any:
        if not lost and get_outbox(site).build_progress() is None:
            lost.append("after the build's end")
            raise ConflictError("the transaction after the build's end")
        return real(site, *args, **kwargs)

    flow.monkeypatch.setattr(vectorize, "tick", loses_once)
    whole_build(flow)
    assert lost
    # The comparison was asked for, and runs on the next ticks while the
    # table keeps answering.
    state = flow.state()
    assert state.missed or state.scanning
    for _ in range(80):
        flow.tick()
        state = flow.state()
        assert state.state == "ready"
        if not (state.missed or state.scanning):
            break
    assert not (state.missed or state.scanning)


def test_keyword_only_site_is_left_alone(
    world: Any,  # noqa: F811
    functional: Any,
) -> None:
    """A site that never turned vector search on gets no chunks table and
    no comparison from the build's end."""
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.maintenance import actions
    from collective.lancedb.site import site_id_of
    from collective.lancedb.vector.state import state_of

    for name in ("one", "two"):
        world.document(name, f"{name} harbor")
    world.tick_until("ready")
    world.drain()
    portal = world.portal
    actions.run(portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker.tick()
        transaction.begin()
        if get_outbox(portal).build_progress() is None:
            break
    world.drain()
    state = state_of(portal)
    assert state is not None and state.state == "absent"
    assert not world.backend.table_exists(chunks_table_name(site_id_of(portal)))
    # Nothing is left to do: the worker does not spin.
    assert world.worker.tick() is False
