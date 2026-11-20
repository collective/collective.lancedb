"""After a rollback, newer writes are not refused, and the text is current.

A rollback takes back a table whose rows carry older generations than the
writes the table taken over had. The merge refuses only a generation
older than the stored row's (spec 01 4.3, rule 12), so writes after the
rollback go through; rows of a text older than the document's are used
by no search (spec 11, R0) and a reconciliation pass writes them again.
Both on the fake backend and on LanceDB. The steps are those of the review's
probe, unchanged.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
import transaction

from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild

from .test_body_version_binding import NEW
from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import reconcile
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def rows(world: World) -> list[tuple[str, str]]:  # noqa: F811
    """The document's live rows: (generation, body)."""
    from collective.lancedb.site import site_id_of

    world.backend.refresh(world.table)
    records = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    return sorted((record.generation, record.body) for record in records)


def roll_back(world: World) -> None:  # noqa: F811
    transaction.begin()
    rebuild.rollback(
        world.portal, world.backend, ensure_writer_state(world.portal), now=time.time()
    )
    transaction.commit()


def switch_edit_roll_back(world: World) -> str:  # noqa: F811
    """A in both tables; a rebuild switches; the edit to B is written in the
    new table; the rollback takes the table with A back. Returns B's
    generation."""
    old = manifest.active_table(world.portal)
    rebuild.start(world.portal, now=time.time())
    transaction.commit()
    for _ in range(40):
        world.worker().tick()
        transaction.begin()
        if manifest.active_table(world.portal) != old:
            break
    assert manifest.active_table(world.portal) != old
    world.edit_text("<p>The public plans</p>")
    world.drain()
    (newer,) = rows(world)
    roll_back(world)
    assert manifest.active_table(world.portal) == old
    (back,) = rows(world)
    assert SECRET in back[1] and back[0] < newer[0]
    return newer[0]


def skipped(world: World) -> int:  # noqa: F811
    return int(world.worker().status().skipped_stale)


def test_an_edit_after_a_rollback_is_written(world: World) -> None:  # noqa: F811
    newer = switch_edit_roll_back(world)
    before = skipped(world)
    world.edit_text("<p>The final plans</p>")
    world.drain()
    ((generation, body),) = rows(world)
    assert "final" in body
    assert generation > newer
    assert skipped(world) == before  # nothing refused


def test_a_grant_after_going_forward_again_writes_the_last_text(
    world: World,  # noqa: F811
) -> None:
    switch_edit_roll_back(world)
    # Edited in the table taken back, then the button again: the other table
    # comes back, whose row is older than that edit.
    world.edit_text("<p>The interim plans</p>")
    world.drain()
    ((interim, _),) = rows(world)
    roll_back(world)
    ((_, body),) = rows(world)
    assert "interim" not in body  # the table back has the older text
    world.grant(NEW)
    world.drain()
    # The table taken back holds an older body than the document's: the
    # granted user is never shown it (spec 11, R0) ...
    found: dict[str, Any] = world.rows_for(NEW)
    assert all("interim" in row.body for row in found.values())
    # ... and a reconciliation pass alone, with no trigger, writes the last
    # text again.
    reconcile(world)
    ((generation, body),) = rows(world)
    assert "interim" in body
    assert generation > interim
    found = world.rows_for(NEW)
    assert found, "the granted user reads the row"
    assert all("interim" in row.body for row in found.values())
