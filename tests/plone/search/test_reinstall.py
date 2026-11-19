"""Uninstalling the add-on and installing it again, on the fake backend
and LanceDB: the table left in the directory is used again, and the
build after the install brings it up to date with what changed meanwhile
(a deleted document becomes a tombstone, an edited one gets its new
text)."""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from plone.app.textfield.value import RichTextValue
from plone.base.utils import get_installer

from collective.lancedb.maintenance import manifest
from collective.lancedb.site import site_id_of
from plone import api

from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def installer(world: World) -> Any:  # noqa: F811
    return get_installer(world.portal, world.portal.REQUEST)


def test_install_again_uses_the_same_table_and_catches_up(
    world: World,  # noqa: F811
) -> None:
    portal = world.portal
    table = manifest.active_table(portal)
    deleted, edited = world.other, world.uid
    assert {uid for uid, _ in world.backend.row_keys(table, site_id_of(portal))} >= {
        deleted,
        edited,
    }

    installer(world).uninstall_product("collective.lancedb")
    transaction.commit()
    # While the add-on is out: one document deleted, one edited.
    api.content.delete(obj=portal["other"])
    portal["doc"].text = RichTextValue(
        "<p>The public plans</p>", "text/html", "text/x-html-safe"
    )
    portal["doc"].reindexObject()
    transaction.commit()

    installer(world).install_product("collective.lancedb")
    transaction.commit()
    world.tick_until_ready()
    world.drain()

    # The same table, used again.
    assert manifest.active_table(portal) == table
    world.backend.refresh(table)
    states = world.backend.row_states(table, [deleted, edited])
    # The deleted document's row is a tombstone.
    assert states[deleted].is_deleted
    # The edited document's row has its new text.
    assert not states[edited].is_deleted
    (record,) = world.backend.read_records(
        table, site_id_of(portal), uids=[edited], limit=1
    )
    assert "public" in record.body
    assert SECRET not in record.body
