"""Just after a lease takeover, an ACL change is written with the text.

The previous holder of an expired lease may have written what the outbox
does not know of. For two lease lifetimes after a takeover (the time is
kept in the site's writer state), an ACL-only change is written as an
upsert of the object (spec 07 5.6, W3; ``settle_kind``), so a row the
previous holder left with an older text gets the current one with the new
ACL. On the fake backend and on LanceDB, through the worker.

The row an earlier holder left is made here with a write of the same
generation as the stored row (the merge accepts it, as it accepts a
retry): a text the outbox does not know of. After the window, the change
is an ACL-only update again: the grant still reaches the row (it is not
refused), and the row keeps the text it has.
"""

from __future__ import annotations

import dataclasses
import time

import pytest
import transaction

from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.site import site_id_of

from .test_body_version_binding import NEW
from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def live_row(world: World) -> tuple[str, str]:  # noqa: F811
    world.backend.refresh(world.table)
    (record,) = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    return record.generation, record.body


def an_earlier_holder_left_the_old_text(world: World) -> str:  # noqa: F811
    """The text is public now; a write the outbox does not know of puts the
    secret text back with the row's own generation. Returns it."""
    world.edit_text("<p>The public plans</p>")
    world.drain()
    world.backend.refresh(world.table)
    (record,) = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    assert "public" in record.body
    old = dataclasses.replace(record, body=record.body.replace("public", SECRET))
    world.backend.apply(world.table, WriteBatch(upserts=(old,), indexed_at=old_now()))
    generation, body = live_row(world)
    assert SECRET in body and generation == record.generation
    return generation


def old_now() -> object:
    from datetime import UTC
    from datetime import datetime

    return datetime.now(UTC)


def took_over(world: World, at: float) -> None:  # noqa: F811
    transaction.begin()
    ensure_writer_state(world.portal).note_takeover(at)
    transaction.commit()


def test_a_grant_just_after_a_takeover_writes_the_current_text(
    world: World,  # noqa: F811
) -> None:
    before = an_earlier_holder_left_the_old_text(world)
    took_over(world, time.time())
    world.grant(NEW)
    world.drain()
    generation, body = live_row(world)
    assert "public" in body and SECRET not in body
    assert generation > before  # the grant's generation
    found = world.rows_for(NEW)
    assert found, "the granted user reads the row"
    assert all(SECRET not in row.body for row in found.values())


def test_after_the_window_a_grant_is_an_acl_only_update_again(
    world: World,  # noqa: F811
) -> None:
    before = an_earlier_holder_left_the_old_text(world)
    ttl = world.worker().worker_settings.lease_ttl
    took_over(world, time.time() - 2 * ttl - 1)
    world.grant(NEW)
    world.drain()
    generation, body = live_row(world)
    # Not refused: the grant reaches the row, with its generation ...
    assert generation > before
    assert world.rows_for(NEW), "the granted user reads the row"
    # ... and only the ACL changed: the row keeps the text it had.
    assert SECRET in body
