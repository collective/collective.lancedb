"""After a lease takeover, the text an earlier holder left is never shown.

The previous holder of an expired lease may have written what the outbox
does not know of: here, the older secret text, with the body version it
had when that text was current (a writer writes the version of its own
snapshot, spec 11 W0). That row holds an older version than the
document's, so no search uses it (R0): the granted user is never shown
the secret, at any time after the takeover. On the fake backend and on
LanceDB, through the worker.
"""

from __future__ import annotations

import dataclasses

import pytest
import transaction

from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.site import site_id_of

from .test_body_version_binding import NEW
from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import item_of
from .test_body_version_binding import reconcile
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
    secret text back, with the version it had while it was current.
    Returns the row's generation."""
    transaction.begin()
    secret_version = get_outbox(world.portal).body_versions[world.uid]
    world.edit_text("<p>The public plans</p>")
    world.drain()
    world.backend.refresh(world.table)
    (record,) = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    assert "public" in record.body
    old = dataclasses.replace(
        record,
        body=record.body.replace("public", SECRET),
        body_version=secret_version,
    )
    world.backend.apply(world.table, WriteBatch(upserts=(old,), indexed_at=old_now()))
    generation, body = live_row(world)
    assert SECRET in body and generation == record.generation
    return generation


def old_now() -> object:
    from datetime import UTC
    from datetime import datetime

    return datetime.now(UTC)


def test_the_text_an_earlier_holder_left_is_never_shown(
    world: World,  # noqa: F811
) -> None:
    an_earlier_holder_left_the_old_text(world)
    world.grant(NEW)
    world.drain()
    # Whatever the stored row holds, the granted user is never shown the
    # secret: no row of an older body is used.
    found = world.rows_for(NEW)
    assert all(SECRET not in row.body for row in found.values())
    response = world.search(NEW)
    assert SECRET not in str(response)


def test_after_the_takeover_a_pass_brings_the_current_text_back(
    world: World,  # noqa: F811
) -> None:
    """The pair of the test above: the document is not lost for good."""
    an_earlier_holder_left_the_old_text(world)
    world.grant(NEW)
    world.drain()
    # The row carries an older body version: out of the search until a
    # reconciliation pass has it written again, with no other trigger.
    assert item_of(world, world.search(NEW)) is None
    reconcile(world)
    response = world.search(NEW)
    assert SECRET not in str(response)
    item = item_of(world, response)
    assert item is not None and item["snippet"] is not None
    assert "public" in item["snippet"]["text"]
