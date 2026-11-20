"""A rollback must not let an old private text out (spec 08-F2).

The steps are those of the probe that found it, unchanged: a private text A
is indexed and a rebuild switches tables (the previous table keeps A); the
document is edited to B and the worker writes it; the rollback takes the
table with A back; a new user is granted Reader and the worker runs; the
user searches over HTTP. The probe's assertions showed A in the snippet;
here they are the safe side: the row of A holds an older body version than
the document's, so no search uses it whatever ACL the grant gives it (spec
11, R0), and after a reconciliation pass or a whole build the snippet
shows B. On the fake backend and on LanceDB.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
import transaction

from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild

from .test_body_version_binding import NEW
from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import item_of
from .test_body_version_binding import no_secret
from .test_body_version_binding import reconcile
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def roll_back_then_grant(world: World) -> None:  # noqa: F811
    """The probe's steps 1 to 4, as they were run."""
    # 1. A is indexed; a rebuild switches tables, the previous one keeps A.
    old = manifest.active_table(world.portal)
    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if manifest.active_table(world.portal) != old:
            break
    assert manifest.active_table(world.portal) != old
    # 2. The document is edited to B, and the worker writes it.
    world.edit_text("<p>The public plans</p>")
    world.drain()
    assert not world.unsettled()
    assert SECRET not in json.dumps(world.search(NEW))
    # 3. The rollback takes the table with A back.
    transaction.begin()
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()
    assert manifest.active_table(world.portal) == old
    # 4. The user is granted Reader, and the worker runs.
    world.grant(NEW)
    world.drain()


def test_rollback_then_grant_shows_no_old_text(world: World) -> None:  # noqa: F811
    roll_back_then_grant(world)
    # 5. The user searches.
    response = world.search(NEW)
    no_secret(world, response)
    rows = world.rows_for(NEW)
    assert SECRET not in json.dumps({uid: row.body for uid, row in rows.items()})
    # A word only the older text has finds nothing.
    assert item_of(world, world.search(NEW, SECRET)) is None
    # A reconciliation pass writes the current text again, with no trigger.
    reconcile(world)
    response = world.search(NEW)
    assert SECRET not in json.dumps(response)
    item = item_of(world, response)
    assert item is not None and item["snippet"] is not None
    assert "public" in item["snippet"]["text"]
    if world.kind == "embedded":
        # The fake backend matches scripted uids, whatever the words.
        assert item_of(world, world.search(NEW, SECRET)) is None


def test_after_a_whole_build_the_current_text_is_shown(world: World) -> None:  # noqa: F811
    roll_back_then_grant(world)
    # The administrator indexes every document again, to the end.
    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if get_outbox(world.portal).build_progress() is None:
            break
    world.drain()
    response = world.search(NEW)
    assert SECRET not in json.dumps(response)
    item = item_of(world, response)
    assert item is not None
    assert item["snippet"] is not None, item["snippet_unavailable"]
    assert "public" in item["snippet"]["text"]


def test_rollback_is_refused_while_a_build_runs(world: World) -> None:  # noqa: F811
    old = manifest.active_table(world.portal)
    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if manifest.active_table(world.portal) != old:
            break
    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    with pytest.raises(actions.ActionRefused, match="being built"):
        actions.run(world.portal, "rollback", now=time.time())
    transaction.abort()
    assert manifest.active_table(world.portal) != old


def test_going_forward_again_never_shows_the_table_taken_back(
    world: World,  # noqa: F811
) -> None:
    """Pressing the button again takes the other table back: it holds A,
    and a later grant must not show it either."""
    # A is indexed; a rebuild switches tables: both hold A.
    old = manifest.active_table(world.portal)
    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if manifest.active_table(world.portal) != old:
            break
    newer = manifest.active_table(world.portal)
    assert newer != old
    # Back to the first table; the text becomes B and every document is
    # indexed again, to the end.
    transaction.begin()
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()
    world.edit_text("<p>The public plans</p>")
    world.drain()
    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if get_outbox(world.portal).build_progress() is None:
            break
    world.drain()
    # Forward again: the newer table still holds A.
    transaction.begin()
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()
    assert manifest.active_table(world.portal) == newer
    world.grant(NEW)
    world.drain()
    no_secret(world, world.search(NEW))
    rows = world.rows_for(NEW)
    assert all(SECRET not in row.body for row in rows.values())


def live_uids(world: World) -> set[str]:  # noqa: F811
    """The uids with a live (not deleted) row in the active table."""
    from collective.lancedb.site import site_id_of

    transaction.begin()
    table = manifest.active_table(world.portal)
    world.backend.refresh(table)
    return {uid for uid, _ in world.backend.row_keys(table, site_id_of(world.portal))}


def test_document_deleted_after_the_switch_is_deleted_again_by_the_build(
    world: World,  # noqa: F811
) -> None:
    """A document deleted after a switch comes back as a live row with its
    text when the switch is undone. The whole build after the rollback
    writes the documents of the catalog only: its end deletes the rows of
    the documents the catalog no longer has. The documents the catalog has
    keep their rows."""
    from plone import api

    old = manifest.active_table(world.portal)
    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if manifest.active_table(world.portal) != old:
            break
    gone = world.uid
    api.content.delete(obj=world.portal["doc"])
    transaction.commit()
    world.drain()
    assert gone not in live_uids(world)
    transaction.begin()
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()
    # The table taken back still has the deleted document's row.
    assert gone in live_uids(world)
    kept = live_uids(world) - {gone}
    assert world.other in kept

    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(60):
        world.worker().tick()
        transaction.begin()
        if get_outbox(world.portal).build_progress() is None:
            break
    world.drain()
    live = live_uids(world)
    assert gone not in live
    # The documents the catalog has are not touched.
    assert kept <= live


def test_a_failed_build_after_a_rollback_never_shows_the_old_text(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build after a rollback stops with an error: the older text is
    still never shown, and indexing every document again, to the end,
    shows the current text."""
    from collective.lancedb.indexing import plone as plone_session
    from collective.lancedb.indexing.worker import BuildUnavailable

    roll_back_then_grant(world)

    real = plone_session.PloneSession.build_uids
    failures = [1]

    def fails_once(self: Any, after: Any, limit: int) -> list[str]:
        if failures:
            failures.pop()
            raise BuildUnavailable("uid_index_missing")
        return list(real(self, after, limit))

    monkeypatch.setattr(plone_session.PloneSession, "build_uids", fails_once)
    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(10):
        world.worker().tick()
        transaction.begin()
        progress = get_outbox(world.portal).build_progress()
        if progress is None or progress.error is not None:
            break
    progress = get_outbox(world.portal).build_progress()
    assert progress is not None and progress.error == "uid_index_missing"
    # Stopped: the older text is still not shown.
    no_secret(world, world.search(NEW))

    # Pressing again starts the build anew; at its end the text is shown.
    actions.run(world.portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if get_outbox(world.portal).build_progress() is None:
            break
    world.drain()
    item = item_of(world, world.search(NEW))
    assert item is not None and item["snippet"] is not None
