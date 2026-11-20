"""The worker writes the body version it read with the body (spec 11, W0).

The version comes from the edit's transaction; the worker reads it in the
snapshot it extracts the text in, and creates one only for a document that
has none. A row therefore always holds a body together with the version
that body had.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from ZODB.POSException import ConflictError

from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.site import site_id_of

from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def stored(world: World) -> Any:  # noqa: F811
    world.backend.refresh(world.table)
    (record,) = world.backend.read_records(
        world.table, site_id_of(world.portal), uids=(world.uid,), limit=5
    )
    return record


def current(world: World) -> int | None:  # noqa: F811
    transaction.begin()
    found: int | None = get_outbox(world.portal).body_versions.get(world.uid)
    return found


def test_a_row_holds_the_current_version_and_this_codes_contract(
    world: World,  # noqa: F811
) -> None:
    record = stored(world)
    assert record.body_version == current(world) is not None
    assert record.body_contract == BODY_CONTRACT


def test_an_edit_while_the_worker_writes_leaves_the_old_pair(
    world: World,  # noqa: F811
) -> None:
    world.edit_text("<p>The first plans</p>")
    first = current(world)
    original = world.backend.apply
    edited: list[int | None] = []

    def apply_after_an_edit(table: Any, batch: Any) -> Any:
        if not edited:
            # Another request commits a new text while this tick, which
            # extracted the first one, is about to write it.
            connection = world.db.open()
            try:
                portal = connection.root()["Application"][world.portal.getId()]
                from plone.app.textfield.value import RichTextValue

                doc = portal["doc"]
                doc.text = RichTextValue(
                    "<p>The second plans</p>", "text/html", "text/x-html-safe"
                )
                doc.reindexObject()
                transaction.get().commit()
                edited.append(get_outbox(portal).body_versions.get(world.uid))
            finally:
                connection.close()
        return original(table, batch)

    world.backend.apply = apply_after_an_edit  # type: ignore[method-assign]
    try:
        world.worker().tick()
    finally:
        world.backend.apply = original  # type: ignore[method-assign]
    transaction.begin()
    record = stored(world)
    # The first text with its own version, which is no longer current.
    assert "first" in record.body
    assert record.body_version == first
    assert edited[0] not in (None, first)
    world.drain()
    record = stored(world)
    assert "second" in record.body
    assert record.body_version == current(world) == edited[0]


def test_a_document_without_a_version_gets_one_when_extracted(
    world: World,  # noqa: F811
) -> None:
    transaction.begin()
    get_outbox(world.portal).body_versions.pop(world.uid)
    world.portal["doc"].reindexObject(idxs=["allowedRolesAndUsers"])
    # The reindex above queues no body work; ask for the body.
    get_outbox(world.portal).add(world.uid, "upsert", now=0)
    transaction.commit()
    world.drain()
    made = current(world)
    assert made is not None
    assert stored(world).body_version == made


def test_a_document_with_a_version_keeps_it_when_extracted(
    world: World,  # noqa: F811
) -> None:
    before = current(world)
    transaction.begin()
    get_outbox(world.portal).add(world.uid, "upsert", now=0)
    transaction.commit()
    world.drain()
    assert current(world) == before
    assert stored(world).body_version == before


def test_two_transactions_making_a_version_for_one_uid_conflict(
    world: World,  # noqa: F811
) -> None:
    transaction.begin()
    get_outbox(world.portal).body_versions.pop(world.uid)
    transaction.commit()
    first = world.db.open(transaction_manager=transaction.TransactionManager())
    second = world.db.open(transaction_manager=transaction.TransactionManager())
    try:
        for connection, value in ((first, 1), (second, 2)):
            portal = connection.root()["Application"][world.portal.getId()]
            get_outbox(portal).body_versions[world.uid] = value
        first.transaction_manager.commit()
        with pytest.raises(ConflictError):
            second.transaction_manager.commit()
    finally:
        second.transaction_manager.abort()
        first.close()
        second.close()
