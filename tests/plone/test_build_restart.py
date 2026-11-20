"""Building the index again from empty into a new table (spec 08, 4.4 and
8.3): the new number is never one used before, a leftover table of that
name is made again from empty, and no table a rollback needs is dropped.

Every test ends with the same checks: the new table holds every document
of the catalog, rows that were only in a leftover table are gone, and the
tables that were active and previous before are still there."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
import transaction
from tests.versions import TEST_VERSION
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.indexing.worker import RESET_TARGET_IS_PREVIOUS
from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from collective.lancedb.site import site_id_of
from plone import api

from .test_rebuild_worker import Rig
from .test_rebuild_worker import rig  # noqa: F401

pytestmark = pytest.mark.plone

GHOST = "f" * 32


def table(rig: Rig, seq: int) -> Any:  # noqa: F811
    return documents_table_name(site_id_of(rig.portal), seq)


def catalog_uids(rig: Rig) -> set[str]:  # noqa: F811
    transaction.begin()
    return {
        brain.UID for brain in rig.portal.portal_catalog.unrestrictedSearchResults()
    }


def ghost(rig: Rig, name: Any) -> None:  # noqa: F811
    """A row in table ``name`` of a document the site does not have."""
    rig.backend.ensure_table(name)
    record = DocumentRecord(
        site_id=site_id_of(rig.portal),
        uid=GHOST,
        generation="0" * 16,
        title="ghost",
        description=None,
        body="ghost",
        filters=FilterColumns(("Anonymous",), None, None),
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )
    rig.backend.apply(name, WriteBatch(upserts=(record,), indexed_at=datetime.now(UTC)))


def restart(rig: Rig) -> Any:  # noqa: F811
    actions.run(rig.portal, "build_restart", now=time.time())
    transaction.commit()
    return manifest.active_table(rig.portal)


def built_again(rig: Rig, kept: tuple[Any, ...] = ()) -> Any:  # noqa: F811
    """Run the build to its end, then check what every test checks."""
    rig.settle()
    marker = build_store.load(rig.portal)
    assert isinstance(marker, Marker) and marker.state == READY
    record = manifest.read(rig.portal)
    assert record is not None and not record.fresh_pending
    active = manifest.active_table(rig.portal)
    assert catalog_uids(rig) <= rig.uids_in(active)
    assert GHOST not in rig.uids_in(active)
    for name in kept:
        assert rig.backend.table_exists(name), name
    return active


def switched(rig: Rig) -> None:  # noqa: F811
    """Table 2 active, table 1 previous."""
    rig.start()
    rig.until_switched()


def test_new_table_holds_every_document_after_restart(rig: Rig) -> None:  # noqa: F811
    for number in range(3, 8):
        api.content.create(
            container=rig.portal, type="Document", id=f"doc{number}", title="T"
        )
    transaction.commit()
    rig.settle()
    first = manifest.active_table(rig.portal)
    new = restart(rig)
    assert new == table(rig, 2)
    assert built_again(rig, kept=(first,)) == new


def test_restart_after_switch_and_rollback_uses_a_new_table(rig: Rig) -> None:  # noqa: F811
    switched(rig)
    with use_settings(rig.settings):
        rebuild.rollback(
            rig.portal, rig.backend, ensure_writer_state(rig.portal), now=time.time()
        )
    transaction.commit()
    record = manifest.read(rig.portal)
    assert record is not None and (record.active, record.previous) == (1, 2)
    # Table 2 is the previous one: a new build never reuses it.
    assert restart(rig) == table(rig, 3)
    built_again(rig, kept=(table(rig, 1), table(rig, 2)))


def test_restart_with_leftover_of_failed_rebuild(rig: Rig) -> None:  # noqa: F811
    rig.start()
    rig.tick(2)  # the rebuild's table is made and rows are copied
    IAnnotations(rig.portal)[manifest.REBUILD_KEY]["failed_reason"] = "x"
    transaction.commit()
    ghost(rig, table(rig, 2))
    # The restart discards the rebuild and takes the next number.
    assert restart(rig) == table(rig, 3)
    assert manifest.build_table(rig.portal) is None
    built_again(rig, kept=(table(rig, 1), table(rig, 2)))
    assert table(rig, 2) in manifest.unused_tables(rig.portal, rig.backend)


def forget_numbers(rig: Rig) -> None:  # noqa: F811
    """A ZODB restored from before table 2 was numbered."""
    stored = IAnnotations(rig.portal)[manifest.MANIFEST_KEY]
    stored["last_seq"] = 1
    transaction.commit()


def test_restart_with_leftover_table_of_old_schema(rig: Rig) -> None:  # noqa: F811
    forget_numbers(rig)
    # Table 2's name holds a table with other columns.
    rig.backend._create_foreign_table(table(rig, 2))
    assert restart(rig) == table(rig, 2)
    built_again(rig, kept=(table(rig, 1),))
    assert rig.backend.read_records(table(rig, 2), site_id_of(rig.portal), limit=10)


def test_leftover_rows_do_not_survive_restart(rig: Rig) -> None:  # noqa: F811
    forget_numbers(rig)
    ghost(rig, table(rig, 2))
    assert restart(rig) == table(rig, 2)
    built_again(rig, kept=(table(rig, 1),))


def test_table_is_not_dropped_after_fresh_pending_is_cleared(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped: list[Any] = []
    drop = rig.backend.drop_table

    def counting(name: Any) -> None:
        dropped.append(name)
        drop(name)

    monkeypatch.setattr(rig.backend, "drop_table", counting)
    new = restart(rig)
    rig.tick()  # the reset tick
    assert not manifest.fresh_pending(rig.portal)
    assert dropped == [new]
    # A row written now must survive every later tick.
    built_again(rig, kept=(table(rig, 1),))
    assert dropped == [new]


def test_reset_never_drops_previous_table(rig: Rig) -> None:  # noqa: F811
    switched(rig)
    before = rig.uids_in(table(rig, 1))
    assert restart(rig) == table(rig, 3)
    # The record of the previous table goes; the table does not.
    assert manifest.previous_table(rig.portal) is None
    built_again(rig, kept=(table(rig, 1), table(rig, 2)))
    assert rig.uids_in(table(rig, 1)) == before


def target_is_previous(rig: Rig) -> Any:  # noqa: F811
    """A wrong record: the table to make again is the previous one."""
    switched(rig)
    new = restart(rig)
    stored = IAnnotations(rig.portal)[manifest.MANIFEST_KEY]
    stored["previous"] = stored["active"]
    transaction.commit()
    ghost(rig, new)  # stands for rows a rollback would need
    return new


def test_reset_target_equal_to_previous_blocks_the_site_with_reason(
    rig: Rig,  # noqa: F811
) -> None:
    new = target_is_previous(rig)
    rig.tick(3)
    status = rig.worker.status()
    assert status.site_blocked[site_id_of(rig.portal)] == RESET_TARGET_IS_PREVIOUS
    # Nothing dropped, nothing written, the mark stays.
    assert GHOST in rig.uids_in(new)
    assert manifest.fresh_pending(rig.portal)
    assert rig.backend.table_exists(table(rig, 1))
    assert rig.backend.table_exists(table(rig, 2))


def test_build_restart_again_clears_reset_target_is_previous(
    rig: Rig,  # noqa: F811
) -> None:
    blocked = target_is_previous(rig)
    rig.tick(2)
    assert site_id_of(rig.portal) in rig.worker.status().site_blocked
    assert restart(rig) == table(rig, 4)
    built_again(rig, kept=(table(rig, 1), table(rig, 2), blocked))
    assert site_id_of(rig.portal) not in rig.worker.status().site_blocked


def test_build_restart_moves_table_and_resets_marker_in_one_transaction(
    rig: Rig,  # noqa: F811
) -> None:
    before = manifest.read(rig.portal)
    actions.run(rig.portal, "build_restart", now=time.time())
    transaction.abort()
    # Aborted: neither the table number nor the marker moved.
    assert manifest.read(rig.portal) == before
    marker = build_store.load(rig.portal)
    assert isinstance(marker, Marker) and marker.state == READY
    new = restart(rig)
    marker = build_store.load(rig.portal)
    assert isinstance(marker, Marker) and marker.state == NOT_BUILT
    assert new == table(rig, 2) and manifest.fresh_pending(rig.portal)
    built_again(rig, kept=(table(rig, 1),))


def test_build_restart_during_a_running_build_starts_from_the_first_uid(
    rig: Rig,  # noqa: F811
) -> None:
    rig.worker.worker_settings = replace(rig.worker.worker_settings, batch_limit=1)
    actions.run(rig.portal, "reindex_all", now=time.time())
    transaction.commit()
    rig.tick(2)
    outbox = get_outbox(rig.portal)
    assert outbox.build_cursor() is not None
    restart(rig)
    outbox = get_outbox(rig.portal)
    progress = outbox.build_progress()
    assert progress is not None and progress.restart and progress.done == 0
    assert outbox.build_cursor() is None
    built_again(rig, kept=(table(rig, 1),))
