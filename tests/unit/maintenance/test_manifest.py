"""The manifest: numbers, versions, drift and holding writes (no Plone)."""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType
from typing import Any

import pytest
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.backend import fts
from collective.lancedb.backend import schema
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import IndexSpec
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance.manifest import MANIFEST_KEY
from collective.lancedb.maintenance.manifest import REBUILD_KEY
from collective.lancedb.maintenance.manifest import ManifestBroken
from collective.lancedb.maintenance.manifest import ManifestMissing
from collective.lancedb.maintenance.manifest import ManifestRecord
from collective.lancedb.maintenance.manifest import TableVersions

NAME = documents_table_name("plone")


def stored(site: Any) -> Any:
    return IAnnotations(site)[MANIFEST_KEY]


def name(seq: int) -> str:
    return documents_table_name("plone", seq)


def versions(**changes: str) -> TableVersions:
    return replace(manifest.current_versions(), **changes)


def record(**values: Any) -> ManifestRecord:
    base = ManifestRecord(
        active=1,
        previous=0,
        last_seq=1,
        fresh_pending=False,
        rollback_until=None,
        versions=manifest.current_versions(),
        previous_versions=None,
    )
    return replace(base, **values)


def start_rebuild(site: Any) -> int:
    seq = manifest.allocate_seq(site)
    IAnnotations(site)[REBUILD_KEY]["seq"] = seq
    return seq


# -- reading ------------------------------------------------------------------


def test_missing_mapping_reads_as_none(bare_site: Any) -> None:
    assert manifest.read(bare_site) is None
    assert manifest.fresh_pending(bare_site) is False
    assert manifest.writes_held(bare_site) is None
    with pytest.raises(ManifestMissing):
        manifest.allocate_seq(bare_site)


def test_fresh_mapping_reads_as_nothing_recorded(site: Any) -> None:
    assert manifest.read(site) == ManifestRecord(0, 0, 0, False, None, None, None)


@pytest.mark.parametrize(
    "key,value",
    [
        ("active", "1"),
        ("active", True),
        ("active", -1),
        ("previous", None),
        ("last_seq", 1.0),
        ("fresh_pending", 0),
        ("rollback_until", "soon"),
        ("rollback_until", True),
        ("versions", {"schema": "x"}),
        ("versions", "x"),
        ("previous_versions", dict.fromkeys(manifest.VERSION_KEYS, 1)),
    ],
)
def test_broken_mapping_raises(site: Any, key: str, value: Any) -> None:
    stored(site)[key] = value
    with pytest.raises(ManifestBroken):
        manifest.read(site)


@pytest.mark.parametrize("key", ["active", "fresh_pending", "rollback_until"])
def test_missing_field_is_broken(site: Any, key: str) -> None:
    del stored(site)[key]
    with pytest.raises(ManifestBroken):
        manifest.read(site)


def test_active_table_defaults_to_first_name(bare_site: Any, site: Any) -> None:
    assert manifest.active_table(bare_site) == NAME
    assert manifest.active_table(site) == NAME
    assert manifest.previous_table(site) is None
    assert manifest.build_table(site) is None
    stored(site)["active"] = 3
    stored(site)["previous"] = 2
    assert manifest.active_table(site) == name(3)
    assert manifest.previous_table(site) == name(2)


def test_broken_manifest_does_not_fall_back(site: Any) -> None:
    stored(site)["active"] = "2"
    with pytest.raises(ManifestBroken):
        manifest.active_table(site)
    with pytest.raises(ManifestBroken):
        manifest.previous_table(site)
    with pytest.raises(ManifestBroken):
        manifest.fresh_pending(site)


# -- drift --------------------------------------------------------------------


def test_drift_without_record_is_missing_only() -> None:
    current = manifest.current_versions()
    for found in (None, record(versions=None, active=0)):
        drift = manifest.check_drift(found, current)
        assert drift.manifest_missing and drift.kind == "none" and not drift.stale
    drift = manifest.check_drift(record(), current)
    assert not drift.manifest_missing and drift.kind == "none"


@pytest.mark.parametrize("key", ["index_config", "normalizer", "extractor"])
def test_drift_kind_index(key: str) -> None:
    drift = manifest.check_drift(record(versions=versions(**{key: "old"})), versions())
    assert drift.kind == "index"
    assert drift.stale == {key: ("old", getattr(versions(), key))}


def test_drift_kind_columns() -> None:
    drift = manifest.check_drift(record(versions=versions(columns="old")), versions())
    assert drift.kind == "columns"


def test_drift_kind_schema() -> None:
    drift = manifest.check_drift(record(versions=versions(schema="old")), versions())
    assert drift.kind == "schema"


def test_drift_takes_the_heavier_kind() -> None:
    old = versions(schema="a", columns="b", index_config="c", extractor="d")
    drift = manifest.check_drift(record(versions=old), versions())
    assert drift.kind == "schema"
    assert set(drift.stale) == {"schema", "columns", "index_config", "extractor"}
    old = versions(columns="b", normalizer="c")
    assert manifest.check_drift(record(versions=old), versions()).kind == "columns"


def test_index_config_hash_ignores_key_order() -> None:
    reordered = tuple(
        IndexSpec(
            spec.column,
            spec.kind,
            MappingProxyType(dict(reversed(list(spec.options.items())))),
        )
        for spec in reversed(INDEX_PLAN)
    )
    assert manifest.index_config_hash(reordered) == manifest.index_config_hash(
        INDEX_PLAN
    )
    changed = (*INDEX_PLAN[:-1], replace(INDEX_PLAN[-1], kind="BTREE"))
    assert manifest.index_config_hash(changed) != manifest.index_config_hash(INDEX_PLAN)
    first = INDEX_PLAN[2]
    options = dict(first.options) | {"with_position": False}
    changed = (*INDEX_PLAN[:2], replace(first, options=options), *INDEX_PLAN[3:])
    assert manifest.index_config_hash(changed) != manifest.index_config_hash(INDEX_PLAN)


def test_columns_hash_follows_the_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    before = manifest.columns_hash()
    derived = dict(schema.DERIVED_COLUMNS)
    derived["title_extra"] = derived["title_icu"]
    monkeypatch.setattr(manifest, "DERIVED_COLUMNS", derived)
    monkeypatch.setattr(schema, "DERIVED_COLUMNS", derived)
    assert manifest.columns_hash() != before


def test_column_boosts_do_not_change_any_version_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = manifest.current_versions()
    boosts = tuple((key, value * 3) for key, value in fts.ICU_COLUMN_BOOSTS)
    monkeypatch.setattr(fts, "ICU_COLUMN_BOOSTS", boosts)
    manifest._code_versions.cache_clear()
    try:
        assert manifest.current_versions() == before
    finally:
        manifest._code_versions.cache_clear()


def test_current_versions_name_the_code() -> None:
    current = manifest.current_versions()
    assert current.schema == schema.SCHEMA_VERSION
    assert current.normalizer.startswith("normalize-")
    assert current.extractor == "extract-test-1"
    assert len(current.columns) == len(current.index_config) == 16


# -- numbers ------------------------------------------------------------------


def test_effective_seq_reads_zero_as_one() -> None:
    assert manifest.effective_seq(None) == 1
    assert manifest.effective_seq(record(active=0)) == 1
    assert manifest.effective_seq(record(active=4)) == 4


def test_allocate_seq_never_reuses_a_number(site: Any) -> None:
    assert manifest.allocate_seq(site) == 2
    assert manifest.allocate_seq(site) == 3
    assert manifest.read(site).last_seq == 3  # type: ignore[union-attr]
    stored(site)["last_seq"] = 0
    stored(site)["active"] = 5
    assert manifest.allocate_seq(site) == 6


def test_allocate_seq_skips_previous_after_rollback(site: Any) -> None:
    manifest.record_first_build(site)
    seq = start_rebuild(site)
    assert seq == 2
    IAnnotations(site)[REBUILD_KEY].clear()
    manifest.record_switch(site, seq, now=10.0)
    manifest.record_rollback(site, now=20.0)
    found = manifest.read(site)
    assert found is not None and (found.active, found.previous) == (1, 2)
    stored(site)["last_seq"] = 0  # a lost record must not hand out 2 again
    assert manifest.record_restart(site) == 3
    assert manifest.allocate_seq(site) == 4


def test_allocate_seq_skips_discarded_rebuild(site: Any) -> None:
    manifest.record_first_build(site)
    assert start_rebuild(site) == 2
    stored(site)["last_seq"] = 0  # only the rebuild record knows 2
    assert manifest.allocate_seq(site) == 3
    IAnnotations(site)[REBUILD_KEY].clear()  # discarded
    assert manifest.allocate_seq(site) == 4


def test_restart_sets_fresh_pending(site: Any) -> None:
    manifest.record_first_build(site)
    assert manifest.fresh_pending(site) is False
    manifest.record_restart(site)
    assert manifest.fresh_pending(site) is True
    manifest.clear_fresh_pending(site)
    assert manifest.fresh_pending(site) is False


# -- writes -------------------------------------------------------------------


def test_first_build_only_when_active_is_zero(site: Any, extractor: list[str]) -> None:
    manifest.record_first_build(site)
    first = manifest.read(site)
    assert first is not None
    assert (first.active, first.last_seq) == (1, 1)
    assert first.versions == manifest.current_versions()
    stored(site)["active"] = 2
    extractor[0] = "extract-test-2"
    manifest.record_first_build(site)
    assert manifest.read(site) == replace(first, active=2)


def test_reindex_keeps_seq_previous_and_index_config(
    site: Any, extractor: list[str]
) -> None:
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    stored(site)["versions"] = dict(
        stored(site)["versions"], index_config="old", extractor="old"
    )
    before = manifest.read(site)
    assert before is not None
    extractor[0] = "extract-test-2"
    manifest.record_reindex_done(site)
    after = manifest.read(site)
    assert after is not None and after.versions is not None
    assert after.versions.extractor == "extract-test-2"
    assert after.versions.index_config == "old"
    assert replace(after, versions=before.versions) == before


def test_switch_keeps_extractor_version(site: Any, extractor: list[str]) -> None:
    manifest.record_first_build(site)
    stored(site)["versions"] = dict(stored(site)["versions"], index_config="old")
    first = manifest.read(site)
    assert first is not None
    extractor[0] = "extract-test-2"
    seq = manifest.allocate_seq(site)
    manifest.record_switch(site, seq, now=100.0)
    after = manifest.read(site)
    assert after is not None and after.versions is not None
    assert (after.active, after.previous) == (seq, 1)
    assert after.versions.extractor == "extract-test-1"
    assert after.versions.index_config == manifest.current_versions().index_config
    assert after.previous_versions == first.versions
    assert after.rollback_until == 100.0 + manifest.ROLLBACK_KEEP_SECONDS


def test_switch_without_record_keeps_table_one_as_previous(site: Any) -> None:
    seq = manifest.allocate_seq(site)
    manifest.record_switch(site, seq, now=1.0)
    found = manifest.read(site)
    assert found is not None
    assert (found.active, found.previous) == (2, 1)
    assert found.versions == manifest.current_versions()
    assert manifest.previous_table(site) == NAME


def test_rollback_swaps_tables_and_versions(site: Any) -> None:
    manifest.record_first_build(site)
    stored(site)["versions"] = dict(stored(site)["versions"], index_config="old")
    first = manifest.read(site)
    assert first is not None
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    switched = manifest.read(site)
    assert switched is not None
    manifest.record_rollback(site, now=50.0)
    back = manifest.read(site)
    assert back is not None
    assert (back.active, back.previous) == (1, 2)
    assert back.versions == first.versions
    assert back.previous_versions == switched.versions
    assert back.rollback_until == 50.0 + manifest.ROLLBACK_KEEP_SECONDS
    assert manifest.active_table(site) == NAME
    assert manifest.previous_table(site) == name(2)


def test_rollback_without_previous_is_value_error(site: Any) -> None:
    manifest.record_first_build(site)
    with pytest.raises(ValueError):
        manifest.record_rollback(site, now=1.0)


def test_restart_moves_to_next_seq_drops_previous_and_writes_all_versions(
    site: Any,
) -> None:
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    stored(site)["versions"] = dict.fromkeys(manifest.VERSION_KEYS, "old")
    seq = manifest.record_restart(site)
    found = manifest.read(site)
    assert found is not None
    assert seq == 3
    assert found == ManifestRecord(
        active=3,
        previous=0,
        last_seq=3,
        fresh_pending=True,
        rollback_until=None,
        versions=manifest.current_versions(),
        previous_versions=None,
    )
    assert manifest.active_table(site) == name(3)
    assert manifest.previous_table(site) is None


def test_schema_drift_is_gone_after_restart_and_build(site: Any) -> None:
    manifest.record_first_build(site)
    stored(site)["versions"] = dict(stored(site)["versions"], schema="old")
    assert manifest.writes_held(site) == "schema"
    manifest.record_restart(site)
    manifest.clear_fresh_pending(site)
    manifest.on_build_finished(site)
    drift = manifest.check_drift(manifest.read(site), manifest.current_versions())
    assert drift.kind == "none" and not drift.manifest_missing
    assert manifest.writes_held(site) is None


def test_build_finished_picks_first_build_or_reindex(
    site: Any, bare_site: Any, extractor: list[str]
) -> None:
    manifest.on_build_finished(bare_site)  # no mapping: nothing to record
    assert manifest.read(bare_site) is None
    manifest.on_build_finished(site)
    first = manifest.read(site)
    assert first is not None and first.active == 1
    stored(site)["versions"] = dict(stored(site)["versions"], index_config="old")
    extractor[0] = "extract-test-2"
    manifest.on_build_finished(site)
    after = manifest.read(site)
    assert after is not None and after.versions is not None
    assert after.active == 1
    assert after.versions.extractor == "extract-test-2"
    assert after.versions.index_config == "old"


def test_drop_previous_record(site: Any) -> None:
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    manifest.drop_previous_record(site)
    found = manifest.read(site)
    assert found is not None
    assert (found.active, found.previous, found.last_seq) == (2, 0, 2)
    assert found.rollback_until is None and found.previous_versions is None


def test_write_without_mapping_raises_manifest_missing(bare_site: Any) -> None:
    with pytest.raises(ManifestMissing):
        manifest.record_switch(bare_site, 2, now=1.0)
    with pytest.raises(ManifestMissing):
        manifest.record_rollback(bare_site, now=1.0)
    for call in (
        manifest.allocate_seq,
        manifest.record_first_build,
        manifest.record_reindex_done,
        manifest.record_restart,
        manifest.drop_previous_record,
        manifest.clear_fresh_pending,
    ):
        with pytest.raises(ManifestMissing):
            call(bare_site)


def test_writes_held_values(site: Any) -> None:
    assert manifest.writes_held(site) is None  # nothing recorded
    manifest.record_first_build(site)
    assert manifest.writes_held(site) is None
    stored(site)["versions"] = dict(stored(site)["versions"], index_config="old")
    assert manifest.writes_held(site) is None  # index drift: writes go on
    stored(site)["versions"] = dict(stored(site)["versions"], columns="old")
    assert manifest.writes_held(site) == "columns"
    stored(site)["versions"] = dict(stored(site)["versions"], schema="old")
    assert manifest.writes_held(site) == "schema"
    stored(site)["versions"] = dict(manifest.current_versions().__dict__)
    seq = start_rebuild(site)
    assert manifest.writes_held(site) == "rebuild"
    assert manifest.build_table(site) == name(seq)
    IAnnotations(site)[REBUILD_KEY]["failed_reason"] = "verify"
    assert manifest.writes_held(site) is None  # a failed rebuild holds nothing
    manifest.record_restart(site)
    IAnnotations(site)[REBUILD_KEY].clear()
    assert manifest.fresh_pending(site)
    assert manifest.writes_held(site) is None  # fresh_pending does not hold


def test_mappings_hold_builtin_types_only(site: Any) -> None:
    from persistent.mapping import PersistentMapping

    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    start_rebuild(site)
    builtin = (int, float, str, bool, type(None))

    def check(value: Any) -> None:
        if isinstance(value, dict):
            assert type(value) is dict
            for key, item in value.items():
                assert type(key) is str
                check(item)
        else:
            assert isinstance(value, builtin), type(value)

    for key in manifest.KEYS:
        mapping = IAnnotations(site)[key]
        assert type(mapping) is PersistentMapping
        for item in mapping.values():
            check(item)


def test_create_mappings_keeps_what_is_there(site: Any) -> None:
    manifest.record_first_build(site)
    before = {key: dict(IAnnotations(site)[key]) for key in manifest.KEYS}
    manifest.create_mappings(site)
    assert {key: dict(IAnnotations(site)[key]) for key in manifest.KEYS} == before
    manifest.remove_mappings(site)
    assert all(key not in IAnnotations(site) for key in manifest.KEYS)


def test_extractor_version_is_the_extraction_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing.plone import EXTRACTOR_VERSION

    monkeypatch.undo()  # the fixture's stand-in value
    assert manifest.extractor_version() == EXTRACTOR_VERSION
    assert manifest.current_versions().extractor == EXTRACTOR_VERSION


def test_build_finished_without_mapping_does_nothing(bare_site: Any) -> None:
    manifest.on_build_finished(bare_site)
    assert manifest.KEYS[0] not in IAnnotations(bare_site)
    assert manifest.read(bare_site) is None


def test_build_finished_with_broken_manifest_warns_and_returns(
    site: Any, caplog: pytest.LogCaptureFixture
) -> None:
    stored(site)["active"] = "1"
    with caplog.at_level("WARNING", logger="collective.lancedb.maintenance.manifest"):
        manifest.on_build_finished(site)
    assert "cannot be read" in caplog.text
    assert stored(site)["active"] == "1"
    assert stored(site)["versions"] is None


def test_rollback_sets_rollback_until(site: Any) -> None:
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    manifest.record_rollback(site, now=1000.0)
    found = manifest.read(site)
    assert found is not None
    assert found.rollback_until == 1000.0 + manifest.ROLLBACK_KEEP_SECONDS
    assert manifest.ROLLBACK_KEEP_SECONDS == 7 * 86400


def test_writes_held_prefers_rebuild_over_drift(site: Any) -> None:
    manifest.record_first_build(site)
    stored(site)["versions"] = dict(stored(site)["versions"], schema="old")
    assert manifest.writes_held(site) == "schema"
    start_rebuild(site)
    assert manifest.writes_held(site) == "rebuild"


def test_unused_tables_matches_exact_names(site: Any) -> None:
    from collective.lancedb.backend.fake import FakeBackend

    backend = FakeBackend()
    manifest.record_first_build(site)
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)  # 2, prev 1
    building = start_rebuild(site)  # 3
    for table in (name(1), name(2), name(3), name(4), name(7)):
        backend.ensure_table(table)
    for other in (f"{name(1)}__t", f"{name(1)}_x", f"{name(1)}__t01", "chunks__x"):
        backend.ensure_table(other)
    assert building == 3
    assert manifest.unused_tables(site, backend) == sorted([name(4), name(7)])
    # Without a previous table, table 1 is unused too.
    manifest.drop_previous_record(site)
    assert manifest.unused_tables(site, backend) == sorted([name(1), name(4), name(7)])


def test_unused_tables_ignores_other_site_with_longer_key() -> None:
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.backend.schema import table_key

    from .conftest import make_site

    short = make_site("plone")
    manifest.create_mappings(short)
    # A site id made from this site's key: its table names start with
    # this site's first table name.
    other = table_key("plone") + "_x"
    assert documents_table_name(other).startswith(documents_table_name("plone"))
    backend = FakeBackend()
    for table in (
        documents_table_name(other),
        documents_table_name(other, 2),
        documents_table_name("plone2"),
        documents_table_name("plone", 5),
    ):
        backend.ensure_table(table)
    assert manifest.unused_tables(short, backend) == [documents_table_name("plone", 5)]


def test_unused_tables_never_lists_the_active_table(site: Any) -> None:
    from collective.lancedb.backend.fake import FakeBackend

    backend = FakeBackend()
    backend.ensure_table(name(1))
    assert manifest.unused_tables(site, backend) == []  # nothing recorded: table 1
    manifest.record_restart(site)  # active 2, no previous
    backend.ensure_table(name(2))
    assert manifest.unused_tables(site, backend) == [name(1)]
