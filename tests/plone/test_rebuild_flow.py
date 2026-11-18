"""A rebuild and a build from empty as searches see them (spec 08, 5 and
8.3), through the catalog on a real LanceDB directory."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest
import transaction

from collective.lancedb import reasons
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from collective.lancedb.site import site_id_of
from plone import api

from .catalog.test_end_to_end import World
from .catalog.test_end_to_end import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def built(world: World) -> None:  # noqa: F811
    world.document("zebra", "kumquat zebra")
    world.document("other", "kumquat other")
    world.document("plain", "plain words")
    world.tick_until(READY)
    world.drain()
    world.declared.clear()


def start(world: World) -> int:  # noqa: F811
    seq = rebuild.start(world.portal, now=time.time())
    transaction.commit()
    return seq


def tick(world: World, times: int) -> None:  # noqa: F811
    for _ in range(times):
        world.worker.tick()
    transaction.begin()


def until_switched(world: World, limit: int = 60) -> None:  # noqa: F811
    for _ in range(limit):
        tick(world, 1)
        if manifest.writes_held(world.portal) is None:
            assert manifest.build_table(world.portal) is None
            return
    raise AssertionError("the rebuild did not switch")


def live_uids(world: World, table: Any) -> set[str]:  # noqa: F811
    return {uid for uid, _ in world.backend.row_keys(table, site_id_of(world.portal))}


def test_searches_answer_from_active_during_rebuild(world: World) -> None:  # noqa: F811
    built(world)
    old = manifest.active_table(world.portal)
    start(world)
    tick(world, 2)  # the new table is made and copying has begun
    assert manifest.writes_held(world.portal) == "rebuild"
    assert manifest.active_table(world.portal) == old
    assert world.search("kumquat") == ["other", "zebra"]
    assert world.search("kumquat", anonymous=True) == ["other", "zebra"]
    assert world.declared == []
    until_switched(world)
    assert manifest.active_table(world.portal) != old
    assert world.search("kumquat") == ["other", "zebra"]
    assert world.declared == []


def test_deleted_during_rebuild_is_not_returned(world: World) -> None:  # noqa: F811
    built(world)
    uid = world.portal["zebra"].UID()
    start(world)
    tick(world, 1)
    api.content.delete(world.portal["zebra"])
    transaction.commit()
    # The delete waits in the outbox; the catalog drops the document already.
    assert uid in live_uids(world, manifest.active_table(world.portal))
    assert world.search("kumquat") == ["other"]
    until_switched(world)
    world.drain()
    # After the switch the delete reached the new table: not even a candidate.
    assert uid not in live_uids(world, manifest.active_table(world.portal))
    assert world.search("kumquat") == ["other"]


def test_columns_drift_reports_manifest_mismatch(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built(world)
    # An upgrade changes the derived columns: the table cannot be read.
    current = manifest.current_versions()
    changed = replace(current, columns="columns-of-a-new-version")
    monkeypatch.setattr(manifest, "current_versions", lambda: changed)
    assert manifest.writes_held(world.portal) == "columns"
    assert world.search("kumquat") == []
    assert world.declared == [reasons.MANIFEST_MISMATCH]
    world.declared.clear()
    # A rebuild copies the document columns into a table of the new code.
    start(world)
    tick(world, 2)
    assert world.search("kumquat") == []
    assert world.declared == [reasons.MANIFEST_MISMATCH]
    world.declared.clear()
    until_switched(world)
    record = manifest.read(world.portal)
    assert record is not None and record.versions is not None
    assert record.versions.columns == changed.columns
    assert manifest.check_drift(record, changed).kind == "none"
    assert world.search("kumquat") == ["other", "zebra"]
    assert world.declared == []


def test_build_restart_goes_through_not_built(world: World) -> None:  # noqa: F811
    built(world)
    first = manifest.active_table(world.portal)
    actions.run(world.portal, "build_restart", now=time.time())
    transaction.commit()
    new = manifest.active_table(world.portal)
    assert new != first
    # Until the new table is built: empty, and why.
    assert world.search("kumquat") == []
    assert world.declared == [reasons.NOT_BUILT]
    assert world.marker().state == NOT_BUILT
    world.declared.clear()
    world.tick_until(READY)
    world.drain()
    assert world.search("kumquat") == ["other", "zebra"]
    assert world.declared == []
    assert live_uids(world, new) >= {
        world.portal[name].UID() for name in ("zebra", "other", "plain")
    }
    # The table before is kept until the unused tables are deleted.
    assert world.backend.table_exists(first)
    assert first in manifest.unused_tables(world.portal, world.backend)
