"""site.py: site ids, tables and the way searches reach LanceDB."""

from __future__ import annotations

from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend import shared
from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.site import active_table
from collective.lancedb.site import open_for_search
from collective.lancedb.site import site_id_of

pytestmark = pytest.mark.plone


def test_site_id_is_physical_path(integration: Any) -> None:
    portal = integration["portal"]
    assert site_id_of(portal) == "/" + portal.getId()


def test_active_table_of_site(integration: Any) -> None:
    from collective.lancedb.backend.schema import documents_table_name

    portal = integration["portal"]
    assert active_table(portal) == documents_table_name(site_id_of(portal))


def test_open_for_search_returns_backend_table_and_freshness(
    integration: Any,
) -> None:
    from datetime import UTC
    from datetime import datetime

    from collective.lancedb.indexing.state import ensure_writer_state

    portal = integration["portal"]
    backend = FakeBackend()
    table = active_table(portal)
    backend.ensure_table(table)
    result = backend.apply(
        table,
        WriteBatch(
            upserts=(
                DocumentRecord(
                    site_id_of(portal),
                    "u1",
                    "0" * 15 + "1",
                    "T",
                    None,
                    "B",
                    FilterColumns(("a",), None, None),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                ),
            ),
            indexed_at=datetime.now(UTC),
        ),
    )
    ensure_writer_state(portal).publish(table, result.version, now=1.0)
    shared.reset_backend()
    with shared.use_backend(backend):
        handle = open_for_search(portal, now=2.0)
    assert handle.backend is backend
    assert handle.table == table
    assert handle.site_id == site_id_of(portal)
    assert handle.freshness.state == "current"
    assert handle.freshness.opened == result.version


def test_open_for_search_raises_backend_disabled_for_role_none(
    integration: Any,
) -> None:
    shared.reset_backend()
    with pytest.raises(BackendDisabled):  # the test layers have the role none
        open_for_search(integration["portal"])


def test_open_for_search_does_not_create_the_table(integration: Any) -> None:
    portal = integration["portal"]
    backend = FakeBackend()
    shared.reset_backend()
    with shared.use_backend(backend), pytest.raises(TableMissing):
        open_for_search(portal)
    assert not backend.table_exists(active_table(portal))


def bind_with_pair(portal: Any, lancedb: str, pylance: str) -> None:
    from persistent.mapping import PersistentMapping

    from collective.lancedb.store import STORE_KEY

    portal._p_jar.root()[STORE_KEY] = PersistentMapping(
        {
            "store_id": "s1",
            "path": "/srv/lancedb",
            "host_id": None,
            "bound_at": "",
            "lancedb": lancedb,
            "pylance": pylance,
        }
    )


def search_twice(portal: Any) -> None:
    backend = FakeBackend()
    backend.ensure_table(active_table(portal))
    shared.reset_backend()
    with shared.use_backend(backend):
        open_for_search(portal, now=1.0)
        open_for_search(portal, now=2.0)


def test_pair_mismatch_warns_once(
    integration: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from collective.lancedb import site

    portal = integration["portal"]
    monkeypatch.setattr(site, "_writer_pair_checked", False)
    bind_with_pair(portal, "0.1.0", "1.0.0")  # the writer's pair
    search_twice(portal)
    warnings = [r for r in caplog.records if "the writer uses" in r.getMessage()]
    assert len(warnings) == 1
    assert "0.1.0" in warnings[0].getMessage()


def test_same_pair_as_the_writer_does_not_warn(
    integration: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from collective.lancedb import site
    from collective.lancedb.compat import check_installed

    portal = integration["portal"]
    monkeypatch.setattr(site, "_writer_pair_checked", False)
    own = check_installed()
    bind_with_pair(portal, own.lancedb, own.pylance)
    search_twice(portal)
    assert not [r for r in caplog.records if "the writer uses" in r.getMessage()]


def test_pair_is_compared_once_a_writer_bound_the_store(
    integration: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from collective.lancedb import site

    portal = integration["portal"]
    monkeypatch.setattr(site, "_writer_pair_checked", False)
    search_twice(portal)  # no writer yet: nothing to compare
    bind_with_pair(portal, "0.1.0", "1.0.0")
    search_twice(portal)
    warnings = [r for r in caplog.records if "the writer uses" in r.getMessage()]
    assert len(warnings) == 1


def test_active_table_without_manifest_is_the_first_table(integration: Any) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance.manifest import MANIFEST_KEY

    portal = integration["portal"]
    IAnnotations(portal).pop(MANIFEST_KEY, None)  # a site from before the manifest
    assert active_table(portal) == documents_table_name(site_id_of(portal))
    assert active_table(portal) == documents_table_name(site_id_of(portal), 1)


def test_active_table_follows_the_manifest_and_a_broken_one_raises(
    integration: Any,
) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.maintenance import manifest

    portal = integration["portal"]
    manifest.record_first_build(portal)
    manifest.record_switch(portal, manifest.allocate_seq(portal), now=1.0)
    assert active_table(portal) == documents_table_name(site_id_of(portal), 2)
    IAnnotations(portal)[manifest.MANIFEST_KEY]["active"] = "two"
    with pytest.raises(manifest.ManifestBroken):
        active_table(portal)  # never falls back to table 1
