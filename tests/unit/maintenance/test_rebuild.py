"""The rebuild, with the in-memory backend (no Plone)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.backend.records import StepResult
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import rebuild
from collective.lancedb.site import site_id_of

NOW = 1_800_000_000.0
WHEN = datetime(2027, 1, 1, tzinfo=UTC)


class Keep:
    def __init__(self) -> None:
        self.ok = True

    def may_continue(self) -> bool:
        return self.ok


@dataclass
class Rig:
    site: Any
    backend: Any
    state: WriterState = field(default_factory=WriterState)
    keep: Keep = field(default_factory=Keep)
    lease: bool = True
    #: Set the keepalive as lost once this many may_continue calls passed.
    lose_after: int | None = None

    @property
    def site_id(self) -> str:
        return str(site_id_of(self.site))

    def table(self, seq: int) -> Any:
        return documents_table_name(self.site_id, seq)

    @property
    def active(self) -> Any:
        return manifest.active_table(self.site)

    def record(self, uid: str, generation: int = 1, title: str = "t") -> DocumentRecord:
        return DocumentRecord(
            site_id=self.site_id,
            uid=uid,
            generation=f"{generation:016x}",
            title=title,
            description=None,
            body=f"body of {uid}",
            filters=FilterColumns(("Anonymous",), None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )

    def write(self, table: Any, *items: Any) -> None:
        self.backend.ensure_table(table)
        upserts = tuple(i for i in items if isinstance(i, DocumentRecord))
        deletes = tuple(i for i in items if isinstance(i, Tombstone))
        self.backend.apply(
            table, WriteBatch(upserts=upserts, deletes=deletes, indexed_at=WHEN)
        )

    @contextmanager
    def _keepalive(self) -> Iterator[Keep]:
        yield self.keep

    def keepalive(self) -> AbstractContextManager[Keep]:
        return self._keepalive()

    def advance(self, now: float = NOW) -> rebuild.RebuildProgress:
        return rebuild.advance(
            self.site,
            self.backend,
            self.state,
            now=now,
            lease_ok=lambda: self.lease,
            keepalive=self.keepalive,
        )

    def run(self, limit: int = 1000) -> rebuild.RebuildProgress:
        """Advance until the switch or a failure."""
        for _ in range(limit):
            progress = self.advance()
            if progress.switched or progress.failed_reason:
                return progress
        raise AssertionError("the rebuild did not end")

    def stored(self) -> dict[str, Any]:
        from zope.annotation.interfaces import IAnnotations

        return dict(IAnnotations(self.site)[manifest.REBUILD_KEY])


@pytest.fixture
def marker(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    value: list[Any] = [Marker(READY, table_created=True)]
    monkeypatch.setattr(build_store, "load", lambda site: value[0])
    return value


@pytest.fixture
def writer(tmp_path: Any) -> Iterator[None]:
    with use_settings(Settings(role=Role.WRITER, uri=None, client_home=tmp_path)):
        yield


@pytest.fixture
def rig(site: Any, marker: list[Any], writer: None) -> Rig:
    from collective.lancedb.indexing.outbox import ensure_outbox

    ensure_outbox(site)
    found = Rig(site, FakeBackend())
    manifest.record_first_build(site)
    found.write(found.active, *(found.record(f"u{i:03d}") for i in range(7)))
    return found


# -- start ------------------------------------------------------------------


def test_start_twice_raises(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    with pytest.raises(rebuild.RebuildInProgress):
        rebuild.start(rig.site, now=NOW)


def test_start_after_failure_raises_until_discarded(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.lease = True
    rig.stored()  # the record exists
    from zope.annotation.interfaces import IAnnotations

    IAnnotations(rig.site)[manifest.REBUILD_KEY]["failed_reason"] = "x"
    with pytest.raises(rebuild.RebuildInProgress):
        rebuild.start(rig.site, now=NOW)
    rebuild.discard(rig.site, now=NOW)
    assert rebuild.start(rig.site, now=NOW) == 3


def test_start_without_record_does_not_reuse_first_table(
    site: Any, marker: list[Any], writer: None
) -> None:
    # Nothing recorded: the active table is table 1 all the same.
    assert manifest.read(site).active == 0
    assert rebuild.start(site, now=NOW) == 2


def test_switch_without_record_keeps_first_table_as_previous(
    site: Any, marker: list[Any], writer: None
) -> None:
    found = Rig(site, FakeBackend())
    found.write(found.table(1), found.record("a"))
    rebuild.start(site, now=NOW)
    assert found.run().switched
    record = manifest.read(site)
    assert (record.active, record.previous) == (2, 1)
    assert manifest.previous_table(site) == found.table(1)


def test_start_refused_unless_ready(rig: Rig, marker: list[Any]) -> None:
    marker[0] = Marker("building")
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.start(rig.site, now=NOW)
    assert refused.value.reason == "not_ready"
    assert manifest.writes_held(rig.site) is None


def test_start_refused_on_schema_drift(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = manifest.current_versions()
    monkeypatch.setattr(
        manifest, "current_versions", lambda: replace(current, schema="documents-99")
    )
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.start(rig.site, now=NOW)
    assert refused.value.reason == "schema_mismatch"


def test_start_refused_while_fresh_pending(rig: Rig) -> None:
    manifest.record_restart(rig.site)
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.start(rig.site, now=NOW)
    assert refused.value.reason == "fresh_pending"


def test_start_refused_in_role_none(rig: Rig, tmp_path: Any) -> None:
    with (
        use_settings(Settings(role=Role.NONE, uri=None, client_home=tmp_path)),
        pytest.raises(rebuild.RebuildRefused),
    ):
        rebuild.start(rig.site, now=NOW)


def test_start_holds_writes(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    assert manifest.writes_held(rig.site) == "rebuild"


def test_start_uses_a_number_never_used(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    manifest.record_rollback(rig.site, now=NOW)  # active 1, previous 2
    assert rebuild.start(rig.site, now=NOW) == 3


def test_mapping_holds_builtin_types_only(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.advance()
    rig.advance()
    for value in rig.stored().values():
        assert value is None or type(value) in (int, float, str, bool)


# -- the new table ----------------------------------------------------------


def test_build_table_equal_to_active_is_never_dropped(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    from zope.annotation.interfaces import IAnnotations

    # A wrong number: the rebuild's table is the active one.
    IAnnotations(rig.site)[manifest.REBUILD_KEY]["seq"] = 1
    progress = rig.advance()
    assert progress.failed_reason == rebuild.BUILD_TABLE_IN_USE
    assert rig.backend.count_rows(rig.table(1)) == 7


def test_build_table_equal_to_previous_is_never_dropped(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()  # active 2, previous 1
    rebuild.start(rig.site, now=NOW)
    from zope.annotation.interfaces import IAnnotations

    IAnnotations(rig.site)[manifest.REBUILD_KEY]["seq"] = 1
    assert rig.advance().failed_reason == rebuild.BUILD_TABLE_IN_USE
    assert rig.backend.count_rows(rig.table(1)) == 7


def test_leftover_build_table_is_dropped_first(rig: Rig) -> None:
    # A table of the same number left by a ZODB restored from a backup.
    rig.write(rig.table(2), rig.record("stale"))
    rebuild.start(rig.site, now=NOW)
    assert rig.run().switched
    keys = rig.backend.row_keys(rig.table(2), rig.site_id)
    assert "stale" not in {uid for uid, _ in keys}


def test_no_table_is_made_without_lease(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.lease = False
    rig.advance()
    assert not rig.backend.table_exists(rig.table(2))
    assert rig.stored()["table_ready"] is False


# -- copying ----------------------------------------------------------------


def test_copy_follows_uid_order_and_finishes(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rebuild, "COPY_CHUNK", 3)
    rebuild.start(rig.site, now=NOW)
    rig.advance()  # the table
    cursors = []
    while not rig.stored()["copied_all"]:
        rig.advance()
        cursors.append(rig.stored()["cursor"])
    assert cursors == ["u002", "u005", "u006", "u006"]
    assert rig.stored()["copied"] == 7
    progress = rig.run()
    assert progress.switched and progress.copied == 7
    assert rig.backend.row_keys(rig.table(2), rig.site_id) == rig.backend.row_keys(
        rig.table(1), rig.site_id
    )


def test_tombstones_are_not_copied(rig: Rig) -> None:
    rig.write(rig.active, Tombstone(rig.site_id, "u003", f"{2:016x}"))
    rebuild.start(rig.site, now=NOW)
    assert rig.run().switched
    assert rig.backend.row_states(rig.table(2), ["u003"]) == {}
    assert rig.backend.count_rows(rig.table(2)) == 6


def test_copy_keeps_generations_and_text(rig: Rig) -> None:
    rig.write(rig.active, rig.record("u001", 5, title="kept"))
    rebuild.start(rig.site, now=NOW)
    rig.run()
    [record] = rig.backend.read_records(
        rig.table(2), rig.site_id, uids=["u001"], limit=1
    )
    assert record == rig.record("u001", 5, title="kept")


def test_no_copy_without_lease(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.advance()
    rig.lease = False
    rig.advance()
    assert rig.stored()["copied"] == 0
    assert rig.backend.count_rows(rig.table(2)) == 0


def test_build_table_is_maintained_every_optimize_every_rows(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rebuild, "COPY_CHUNK", 2)
    monkeypatch.setattr(rebuild, "OPTIMIZE_EVERY", 4)
    calls: list[Any] = []
    maintain = rig.backend.maintain

    def counting(table: Any, policy: Any, **kwargs: Any) -> Any:
        calls.append((table, policy.retention_seconds, policy.allow_zero_retention))
        return maintain(table, policy, **kwargs)

    monkeypatch.setattr(rig.backend, "maintain", counting)
    rebuild.start(rig.site, now=NOW)
    assert rig.run().switched
    # Once after 4 rows, and once at the end (before the check).
    assert calls == [(rig.table(2), 0, True)] * 2


# -- maintenance and the check ----------------------------------------------


def report_with(steps: tuple[StepResult, ...], interrupted: bool = False) -> Any:
    return MaintenanceReport(
        table="t",
        version_before=1,
        version_after=1,
        unindexed_before=0,
        unindexed_after=0,
        versions_removed=0,
        steps=steps,
        interrupted=interrupted,
    )


def test_maintenance_step_error_fails_rebuild(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = (StepResult("index", True, False, 0.0, "OSError"),)
    monkeypatch.setattr(rig.backend, "maintain", lambda *a, **k: report_with(failing))
    rebuild.start(rig.site, now=NOW)
    progress = rig.run()
    assert progress.failed_reason == rebuild.MAINTENANCE_FAILED


def test_interrupted_maintenance_is_not_a_rebuild_failure(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    skipped = (
        StepResult("index", True, False, 0.0, None),
        StepResult("merge", False, True, 0.0, None),
    )
    maintain = rig.backend.maintain
    reports = [report_with(skipped, interrupted=True)]

    def first_interrupted(table: Any, policy: Any, **kwargs: Any) -> Any:
        if reports:
            return reports.pop()
        return maintain(table, policy, **kwargs)

    monkeypatch.setattr(rig.backend, "maintain", first_interrupted)
    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    progress = rig.advance()  # interrupted: no failure, no switch
    assert (progress.failed_reason, progress.switched) == ("", False)
    assert rig.advance().switched


def test_switch_requires_no_unindexed_rows(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rig.backend, "unindexed_rows", lambda table: 1)
    rebuild.start(rig.site, now=NOW)
    assert rig.run().failed_reason == rebuild.UNINDEXED_ROWS
    assert manifest.read(rig.site).active == 1


def test_switch_requires_matching_uid_and_generation(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    # A write the copy did not see (a lost write): the counts still match.
    rig.write(rig.active, rig.record("u004", 9))
    assert rig.backend.count_rows(rig.table(1)) == rig.backend.count_rows(rig.table(2))
    assert rig.advance().failed_reason == rebuild.ROWS_DIFFER
    assert manifest.read(rig.site).active == 1


def test_switch_publishes_new_table_version(rig: Rig) -> None:
    rig.state.publish(rig.table(1), rig.backend.version(rig.table(1)), now=NOW - 5)
    epoch = rig.state.epoch
    rebuild.start(rig.site, now=NOW)
    rig.run()
    published = rig.state.published()
    assert published is not None
    assert published.table == rig.table(2)
    assert published.version == rig.backend.version(rig.table(2))
    assert published.written_at == NOW
    assert published.epoch == epoch


def test_switch_records_the_tables_and_ends_the_rebuild(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    record = manifest.read(rig.site)
    assert (record.active, record.previous) == (2, 1)
    assert record.rollback_until == NOW + manifest.ROLLBACK_KEEP_SECONDS
    assert rig.stored() == {}
    assert manifest.writes_held(rig.site) is None
    assert manifest.active_table(rig.site) == rig.table(2)


def test_no_switch_without_lease(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    rig.lease = False
    progress = rig.advance()
    assert (progress.switched, progress.failed_reason) == (False, "")
    assert manifest.read(rig.site).active == 1
    rig.lease = True
    assert rig.advance().switched


def test_lost_keepalive_during_check_writes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    row_keys = rig.backend.row_keys

    def lose(table: Any, site_id: str) -> Any:
        rig.keep.ok = False
        return row_keys(table, site_id)

    monkeypatch.setattr(rig.backend, "row_keys", lose)
    before = rig.stored()
    published = rig.state.published()
    progress = rig.advance()
    assert (progress.switched, progress.failed_reason) == (False, "")
    assert rig.stored() == before
    assert rig.state.published() == published
    assert manifest.read(rig.site).active == 1


def test_lost_keepalive_while_reading_the_copy_does_not_switch(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    row_keys = rig.backend.row_keys

    def lose_on_the_copy(table: Any, site_id: str) -> Any:
        if table == rig.table(2):
            rig.keep.ok = False
        return row_keys(table, site_id)

    monkeypatch.setattr(rig.backend, "row_keys", lose_on_the_copy)
    progress = rig.advance()
    assert (progress.switched, progress.failed_reason) == (False, "")
    assert manifest.read(rig.site).active == 1


def test_lost_keepalive_does_not_fail_on_a_mismatch(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The lease went to another process after the maintenance ran: even a
    # failing check writes nothing.
    monkeypatch.setattr(rig.backend, "unindexed_rows", lambda table: 1)
    maintain = rig.backend.maintain

    def lose_after(table: Any, policy: Any, **kwargs: Any) -> Any:
        report = maintain(table, policy, **kwargs)
        rig.keep.ok = False
        return report

    rebuild.start(rig.site, now=NOW)
    while not rig.stored()["copied_all"]:
        rig.advance()
    monkeypatch.setattr(rig.backend, "maintain", lose_after)
    assert rig.advance().failed_reason == ""
    assert rig.stored()["failed_reason"] == ""


# -- failure ----------------------------------------------------------------


def test_failure_stops_further_ticks_and_releases_hold(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rig.backend, "unindexed_rows", lambda table: 1)
    rebuild.start(rig.site, now=NOW)
    rig.run()
    assert manifest.writes_held(rig.site) is None
    stored = rig.stored()
    calls: list[str] = []
    for name in ("read_records", "apply", "maintain", "row_keys", "ensure_table"):
        monkeypatch.setattr(
            rig.backend, name, lambda *a, _n=name, **k: calls.append(_n)
        )
    for _ in range(3):
        assert rig.advance().failed_reason == rebuild.UNINDEXED_ROWS
    assert calls == []
    assert rig.stored() == stored


def test_backend_error_fails_with_its_type(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*args: Any, **kwargs: Any) -> Any:
        raise TableMissing("gone")

    rebuild.start(rig.site, now=NOW)
    rig.advance()
    monkeypatch.setattr(rig.backend, "read_records", missing)
    assert rig.advance().failed_reason == "TableMissing"


def test_discard_forgets_the_rebuild(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.advance()
    rig.advance()
    rebuild.discard(rig.site, now=NOW)
    assert manifest.writes_held(rig.site) is None
    assert manifest.build_table(rig.site) is None
    assert rig.table(2) in manifest.unused_tables(rig.site, rig.backend)
    assert rig.advance() == rebuild.RebuildProgress(0, False, "")


def test_discard_without_rebuild_is_refused(rig: Rig) -> None:
    with pytest.raises(rebuild.RebuildRefused):
        rebuild.discard(rig.site, now=NOW)


def test_nothing_to_do_without_rebuild(rig: Rig) -> None:
    assert rig.advance() == rebuild.RebuildProgress(0, False, "")


# -- rollback ---------------------------------------------------------------


def test_rollback_swaps_back_and_publishes(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    assert rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10) == 1
    record = manifest.read(rig.site)
    assert (record.active, record.previous) == (1, 2)
    published = rig.state.published()
    assert published is not None
    assert (published.table, published.version) == (
        rig.table(1),
        rig.backend.version(rig.table(1)),
    )


def test_rollback_bumps_epoch_once(rig: Rig) -> None:
    # The table taken back lacks the edits since the switch: the chunks of
    # vector search are checked against it again.
    # A switch keeps the epoch (test_switch_publishes_new_table_version).
    rebuild.start(rig.site, now=NOW)
    rig.run()
    epoch = rig.state.epoch
    rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10)
    published = rig.state.published()
    assert published is not None
    assert published.epoch == epoch + 1


def test_refused_rollback_keeps_epoch(rig: Rig) -> None:
    epoch = rig.state.epoch
    with pytest.raises(rebuild.RebuildRefused):
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW)
    assert rig.state.epoch == epoch


def test_rollback_refused_without_previous(rig: Rig) -> None:
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW)
    assert refused.value.reason == "no_previous"


def test_rollback_refused_while_building(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    rebuild.start(rig.site, now=NOW)
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW)
    assert refused.value.reason == "rebuild_in_progress"
    assert manifest.read(rig.site).active == 2


def test_rollback_refused_when_table_is_gone(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    rig.backend.drop_table(rig.table(1))
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW)
    assert refused.value.reason == "previous_table_missing"
    assert manifest.read(rig.site).active == 2


def test_rollback_that_cannot_read_the_version_writes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.errors import BackendReadError

    rebuild.start(rig.site, now=NOW)
    rig.run()
    before = manifest.read(rig.site)
    published = rig.state.published()
    epoch = rig.state.epoch

    def unreadable(table: Any) -> int:
        raise BackendReadError(table)

    monkeypatch.setattr(rig.backend, "version", unreadable)
    with pytest.raises(BackendReadError):
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10)
    # Refused before anything was written: the switch stays as it was.
    assert manifest.read(rig.site) == before
    assert rig.state.published() == published
    assert rig.state.epoch == epoch


def test_unused_tables_is_the_manifests(rig: Rig) -> None:
    assert rebuild.unused_tables is manifest.unused_tables


def test_lost_keepalive_after_midway_maintenance_writes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rebuild, "COPY_CHUNK", 2)
    monkeypatch.setattr(rebuild, "OPTIMIZE_EVERY", 2)
    rebuild.start(rig.site, now=NOW)
    rig.advance()  # the table
    rig.advance()  # two rows: maintenance is due
    maintain = rig.backend.maintain

    def lose_after(table: Any, policy: Any, **kwargs: Any) -> Any:
        report = maintain(table, policy, **kwargs)
        rig.keep.ok = False
        return report

    monkeypatch.setattr(rig.backend, "maintain", lose_after)
    before = rig.stored()
    rig.advance()
    assert rig.stored() == before


def test_progressed_only_when_a_step_was_recorded(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rebuild, "COPY_CHUNK", 4)
    rebuild.start(rig.site, now=NOW)
    rig.lease = False
    assert not rig.advance().progressed  # waits for the lease
    rig.lease = True
    assert rig.advance().progressed  # the table
    assert rig.advance().progressed  # rows copied
    rig.lease = False
    assert not rig.advance().progressed  # three rows wait for the lease
    rig.lease = True
    assert rig.advance().progressed  # the last three rows
    assert rig.advance().progressed  # nothing left: copying ends
    assert rig.advance().switched
    assert not rig.advance().progressed  # no rebuild


def test_failed_rebuild_does_not_progress(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rig.backend, "unindexed_rows", lambda table: 1)
    rebuild.start(rig.site, now=NOW)
    assert rig.run().progressed  # the failure is recorded once
    assert not rig.advance().progressed


# -- going back while a build runs ---------------------------------------------


def test_rollback_refused_while_a_build_runs(rig: Rig) -> None:
    from collective.lancedb.indexing.outbox import get_outbox

    rebuild.start(rig.site, now=NOW)
    rig.run()
    outbox = get_outbox(rig.site)
    assert outbox is not None
    outbox.request_build(now=int(NOW * 1_000_000))
    before = manifest.read(rig.site)
    published = rig.state.published()
    epoch = rig.state.epoch
    with pytest.raises(rebuild.RebuildRefused) as refused:
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10)
    assert refused.value.reason == "build_running"
    # Refused before anything was written.
    assert manifest.read(rig.site) == before
    assert rig.state.published() == published
    assert rig.state.epoch == epoch
    # A build stopped by an error is not running: the rollback goes on.
    outbox.fail_build("BackendWriteError")
    assert rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 20) == 1


def test_rollback_without_an_outbox_is_refused_as_missing_records(
    rig: Rig,
) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.indexing.outbox import OUTBOX_KEY

    rebuild.start(rig.site, now=NOW)
    rig.run()
    del IAnnotations(rig.site)[OUTBOX_KEY]
    before = manifest.read(rig.site)
    with pytest.raises(manifest.ManifestMissing):
        rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10)
    assert manifest.read(rig.site) == before


def test_rollback_goes_on_after_a_failed_build(rig: Rig) -> None:
    """A build stopped by an error is not running: going back is allowed."""
    from collective.lancedb.indexing.outbox import get_outbox

    rebuild.start(rig.site, now=NOW)
    rig.run()
    outbox = get_outbox(rig.site)
    assert outbox is not None
    outbox.request_build(now=int(NOW * 1_000_000))
    outbox.fail_build("BackendReadError")
    assert outbox.build_progress() is not None
    assert rebuild.rollback(rig.site, rig.backend, rig.state, now=NOW + 10) == 1
    assert manifest.read(rig.site).active == 1


# -- the last outcome --------------------------------------------------------


def test_a_switch_leaves_its_outcome_after_the_record_is_cleared(rig: Rig) -> None:
    assert rebuild.last_outcome(rig.site) is None
    rebuild.start(rig.site, now=NOW)
    assert rig.run().switched
    assert rig.stored() == {}
    assert rebuild.last_outcome(rig.site) == {
        "outcome": rebuild.SWITCHED,
        "at": NOW,
        "seq": 2,
        "reason": "",
    }


def test_a_failure_leaves_its_outcome_and_reason(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rig.backend, "unindexed_rows", lambda table: 1)
    rebuild.start(rig.site, now=NOW)
    assert rig.run().failed_reason == rebuild.UNINDEXED_ROWS
    found = rebuild.last_outcome(rig.site)
    assert found is not None
    assert (found["outcome"], found["seq"], found["reason"]) == (
        rebuild.FAILED,
        2,
        rebuild.UNINDEXED_ROWS,
    )
    # Advancing a failed rebuild writes no other outcome.
    rig.advance(now=NOW + 60)
    assert rebuild.last_outcome(rig.site) == found


def test_a_discard_replaces_the_last_outcome(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    rebuild.start(rig.site, now=NOW)
    rig.advance()
    rebuild.discard(rig.site, now=NOW + 5)
    assert rebuild.last_outcome(rig.site) == {
        "outcome": rebuild.DISCARDED,
        "at": NOW + 5,
        "seq": 3,
        "reason": "",
    }


def test_a_running_rebuild_keeps_the_outcome_of_the_one_before(rig: Rig) -> None:
    rebuild.start(rig.site, now=NOW)
    rig.run()
    before = rebuild.last_outcome(rig.site)
    rebuild.start(rig.site, now=NOW + 10)
    progress = rig.advance(now=NOW + 10)
    assert not progress.switched and not progress.failed_reason
    assert rebuild.last_outcome(rig.site) == before


def test_uninstalling_removes_the_last_outcome(rig: Rig) -> None:
    from zope.annotation.interfaces import IAnnotations

    rebuild.start(rig.site, now=NOW)
    rig.run()
    assert manifest.REBUILD_LAST_KEY in IAnnotations(rig.site)
    manifest.remove_mappings(rig.site)
    assert manifest.REBUILD_LAST_KEY not in IAnnotations(rig.site)


def test_a_site_installed_before_the_last_outcome_gets_it_at_the_next_end(
    rig: Rig,
) -> None:
    from zope.annotation.interfaces import IAnnotations

    del IAnnotations(rig.site)[manifest.REBUILD_LAST_KEY]
    assert rebuild.last_outcome(rig.site) is None
    rebuild.start(rig.site, now=NOW)
    assert rig.run().switched
    found = rebuild.last_outcome(rig.site)
    assert found is not None and found["outcome"] == rebuild.SWITCHED
