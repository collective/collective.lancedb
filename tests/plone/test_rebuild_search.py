"""After a rebuild's switch, searches read the new table (real LanceDB):
the catalog's index, the REST service, and the reader's freshness."""

from __future__ import annotations

import time

import pytest
import transaction

from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild

from .catalog.test_end_to_end import World
from .catalog.test_end_to_end import world  # noqa: F401
from .restapi.test_lancedb_search_real import rest_uids

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def switch(world: World, limit: int = 60) -> None:  # noqa: F811
    for _ in range(limit):
        world.worker.tick()
        transaction.begin()
        if manifest.writes_held(world.portal) is None:
            return
    raise AssertionError("the rebuild did not switch")


def test_searches_read_the_new_table_after_switch(
    world: World,  # noqa: F811
) -> None:
    from collective.lancedb.site import open_for_search

    world.document("zebra", "kumquat zebra")
    world.document("plain", "plain words")
    world.tick_until("ready")
    world.drain()
    old = manifest.active_table(world.portal)
    seq = rebuild.start(world.portal, now=time.time())
    transaction.commit()
    doc = world.portal["zebra"]
    doc.title = "kumquat lychee"  # waits in the outbox during the rebuild
    doc.reindexObject()
    transaction.commit()
    switch(world)
    world.drain()
    new = manifest.active_table(world.portal)
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.site import site_id_of

    assert new != old
    assert new == documents_table_name(site_id_of(world.portal), seq)
    # The edit reached the new table only, and both search paths read it.
    assert world.search("lychee") == ["zebra"]
    assert rest_uids(world, "lychee", 10) == [doc.UID()]
    assert world.search("words") == ["plain"]
    handle = open_for_search(world.portal)
    assert handle.table == new
    assert handle.freshness.opened == world.backend.version(new)
