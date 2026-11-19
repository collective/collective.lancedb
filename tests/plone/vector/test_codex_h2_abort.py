"""Review-only H2 abort boundary; product sources are unchanged."""

import time

import pytest
import transaction
from tests.plone.vector.test_worker_to_rest import Flow
from tests.plone.vector.test_worker_to_rest import flow  # noqa: F401
from tests.plone.vector.test_worker_to_rest import until_ready
from tests.plone.vector.test_worker_to_rest import world  # noqa: F401

pytestmark = pytest.mark.plone


def test_codex_h2_abort_after_tombstone_before_chunks(
    flow: Flow,  # noqa: F811
) -> None:
    """A document deleted after a switch comes back with the older table
    on a rollback, and the comparison of the vectors embeds it again. The
    whole build afterwards deletes its row (it is not in the catalog), and
    the deletion reaches its chunks as any deletion does."""
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import ensure_writer_state
    from collective.lancedb.maintenance import actions
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.maintenance import rebuild
    from collective.lancedb.site import site_id_of
    from plone import api

    until_ready(flow)
    portal = flow.portal
    backend = flow.world.backend
    site_id = site_id_of(portal)
    chunks = chunks_table_name(site_id)
    old = manifest.active_table(portal)
    rebuild.start(portal, now=1.0)
    transaction.commit()
    for _ in range(60):
        flow.tick()
        if manifest.active_table(portal) != old:
            break
    gone = portal["doc07"].UID()
    kept = portal["doc03"].UID()
    api.content.delete(obj=portal["doc07"])
    transaction.commit()
    for _ in range(10):
        flow.tick()
    rebuild.rollback(portal, backend, ensure_writer_state(portal), now=time.time())
    transaction.commit()
    until_ready(flow)  # the vectors compared with the rows taken back

    def live() -> set[str]:
        table = manifest.active_table(portal)
        backend.refresh(table)
        return {uid for uid, _ in backend.row_keys(table, site_id)}

    assert gone in live()  # back, with its text

    interrupted = []
    worker = flow.world.worker
    real_after_apply = worker._after_apply

    def abort_before_chunks(session, backend, batch, result, manager):
        if not interrupted and any(item.uid == gone for item in batch.deletes):
            # Native apply has succeeded; abort the ZODB transaction before
            # the real chunks hook, as a lost lease or a conflict would do.
            from ZODB.POSException import ConflictError

            interrupted.append(gone)
            raise ConflictError("codex H2 boundary after native tombstone")
        return real_after_apply(session, backend, batch, result, manager)

    flow.monkeypatch.setattr(worker, "_after_apply", abort_before_chunks)

    actions.run(portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(80):
        flow.tick()
        if get_outbox(portal).build_progress() is None:
            break
    for _ in range(20):
        flow.tick()
    assert not get_outbox(portal).rows_untrusted()
    assert gone not in live()
    backend.refresh(chunks)
    remaining = backend.chunk_generations(chunks, [gone])
    state = flow.state()
    outbox = get_outbox(portal)
    print(
        "CODEX_H2",
        {
            "aborted_once": len(interrupted),
            "document_live": gone in live(),
            "chunks_remain": bool(remaining),
            "rows_untrusted": outbox.rows_untrusted(),
            "build_finished": outbox.build_progress() is None,
            "vector_state": state.state,
            "pending": len(state.pending),
            "failed": len(state.failed),
            "missed": state.missed,
        },
    )
    assert len(interrupted) == 1
    assert remaining == {}, "H2: abort lost the chunk deletion obligation"

    # The documents the catalog has keep their rows and chunks.
    assert kept in live()
    assert kept in backend.chunk_generations(chunks, [kept])
