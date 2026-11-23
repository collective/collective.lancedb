"""Raising the extractor version: the status page asks for every document
to be written again, and stops asking once that is done."""

from __future__ import annotations

from typing import Any

from collective.lancedb.indexing.plone import EXTRACTOR_VERSION
from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance import status

from .test_manifest import stored


def warnings_of(site: Any) -> list[str]:
    collector = status._Collector(site, 0.0)
    status._manifest_items(collector)
    return list(collector.warnings)


def test_a_table_of_the_previous_extractor_asks_for_a_reindex(site: Any) -> None:
    manifest.record_first_build(site)
    assert warnings_of(site) == []
    # Written by the version before the dates were read as the catalog does.
    stored(site)["versions"] = dict(stored(site)["versions"], extractor="extract-1")
    assert EXTRACTOR_VERSION != "extract-1"
    assert "rebuild_needed" in warnings_of(site)
    # Index every document again ends with this.
    manifest.record_reindex_done(site)
    assert "rebuild_needed" not in warnings_of(site)
