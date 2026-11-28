"""The search gate and the build marker read and record the manifest."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from zope.annotation.interfaces import IAnnotations

from collective.lancedb import reasons
from collective.lancedb.catalog import build
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import BUILDING
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.catalog.build_state import Refused
from collective.lancedb.catalog.gate import Gate
from collective.lancedb.catalog.gate import search_gate
from collective.lancedb.indexing.events import BuildFinished
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance.manifest import MANIFEST_KEY
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of

from .conftest import Entrance
from .conftest import set_marker

pytestmark = pytest.mark.plone


@pytest.fixture
def portal(integration: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    portal = integration["portal"]
    monkeypatch.setattr(manifest, "extractor_version", lambda: "extract-test-1")
    manifest.create_mappings(portal)
    return portal


def recorded(portal: Any) -> manifest.ManifestRecord:
    found = manifest.read(portal)
    assert found is not None
    return found


def test_fresh_pending_reads_as_not_built_in_gate(
    portal: Any, entrance: Entrance, search_role: None
) -> None:
    set_marker(portal, READY, table_created=True)
    entrance.backend.ensure_table(active_table(portal))
    assert search_gate(portal).reason is None
    manifest.record_restart(portal)
    # The marker was left ready (set by hand): the table is still not read.
    entrance.calls.clear()
    assert search_gate(portal) == Gate(None, reasons.NOT_BUILT)
    assert entrance.calls == []
    # The worker's reset tick makes the new table and clears the mark.
    entrance.backend.ensure_table(active_table(portal))
    manifest.clear_fresh_pending(portal)
    assert search_gate(portal).reason is None


def test_broken_manifest_is_unavailable_in_gate(
    portal: Any, entrance: Entrance, search_role: None
) -> None:
    set_marker(portal, READY, table_created=True)
    IAnnotations(portal)[MANIFEST_KEY]["fresh_pending"] = "yes"
    entrance.calls.clear()
    assert search_gate(portal) == Gate(None, reasons.LANCE_UNAVAILABLE)
    assert entrance.calls == []


def test_mark_ready_refused_while_fresh_pending(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest.record_restart(portal)
    set_marker(portal, BUILDING, table_created=True)
    monkeypatch.setattr(gate, "table_present", lambda site: True)
    with pytest.raises(Refused):
        build.mark_ready(portal, now=1)
    manifest.clear_fresh_pending(portal)
    assert build.mark_ready(portal, now=2).state == READY


def test_build_end_records_first_build(portal: Any) -> None:
    set_marker(portal, BUILDING)
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    assert recorded(portal).active == 1
    assert recorded(portal).versions == manifest.current_versions()


def test_repaired_build_end_records_first_build(portal: Any) -> None:
    set_marker(portal, BUILDING)
    build.sync_build_state(portal, get_outbox(portal), now_us=5)
    marker = build_store.load(portal)
    assert isinstance(marker, Marker) and marker.state == READY
    assert recorded(portal).active == 1


def test_reindex_of_a_ready_site_is_recorded(
    portal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest.record_first_build(portal)
    manifest.record_switch(portal, manifest.allocate_seq(portal), now=1.0)
    set_marker(portal, READY, table_created=True)
    monkeypatch.setattr(manifest, "extractor_version", lambda: "extract-test-2")
    build.on_build_finished(BuildFinished(site_id_of(portal)))
    found = recorded(portal)
    assert (found.active, found.previous) == (2, 1)
    assert found.versions is not None
    assert found.versions.extractor == "extract-test-2"


def test_broken_manifest_does_not_stop_ready(
    portal: Any, caplog: pytest.LogCaptureFixture
) -> None:
    IAnnotations(portal)[MANIFEST_KEY]["active"] = "1"
    set_marker(portal, BUILDING)
    with caplog.at_level(logging.WARNING):
        build.on_build_finished(BuildFinished(site_id_of(portal)))
    marker = build_store.load(portal)
    assert isinstance(marker, Marker) and marker.state == READY
    assert "manifest" in caplog.text


@pytest.mark.parametrize(
    "key,reason",
    [
        ("schema", reasons.MANIFEST_MISMATCH),
        ("columns", reasons.MANIFEST_MISMATCH),
        ("index_config", None),
        ("normalizer", None),
        ("extractor", None),
    ],
)
def test_drift_in_gate(
    portal: Any, entrance: Entrance, search_role: None, key: str, reason: str | None
) -> None:
    set_marker(portal, READY, table_created=True)
    entrance.backend.ensure_table(active_table(portal))
    manifest.record_first_build(portal)
    stored = IAnnotations(portal)[MANIFEST_KEY]
    stored["versions"] = dict(stored["versions"], **{key: "old"})
    entrance.calls.clear()
    found = search_gate(portal)
    assert found.reason == reason
    # The old table is not opened when its columns differ.
    assert (entrance.calls == []) == (reason is not None)
