"""Interfaces of collective.lancedb."""

from zope import schema
from zope.interface import Interface
from zope.publisher.interfaces.browser import IDefaultBrowserLayer

from collective.lancedb.backend.freshness import FreshnessSettings

#: The lowest retention an administrator may set, in seconds.
RETENTION_FLOOR = 300
#: The time margin above a reader's refresh and grace.
RETENTION_MARGIN = 60
OPTIMIZE_ROWS_FLOOR = 100


def retention_reader_bound(settings: FreshnessSettings | None = None) -> int:
    """The retention a reader needs: old versions must outlive the time a
    reader may keep reading them before it refreshes and gives up."""
    found = settings or FreshnessSettings()
    return int(found.refresh_interval + found.stale_grace + RETENTION_MARGIN)


def retention_minimum() -> int:
    return max(RETENTION_FLOOR, retention_reader_bound())


class ICollectiveLancedbLayer(IDefaultBrowserLayer):
    """Marker interface for the browser layer of this add-on."""


class ILanceDBSettings(Interface):
    """The settings an administrator may change (registry prefix
    ``collective.lancedb``). Only values something reads are here."""

    retention_seconds = schema.Int(
        title="Retention of old table versions (seconds)",
        description=(
            "How long the files of old table versions are kept after an "
            "optimization. Readers on other hosts may still read them; the "
            "value cannot be lower than their refresh time plus a margin."
        ),
        default=900,
        min=retention_minimum(),
        required=True,
    )
    optimize_rows = schema.Int(
        title="Rows written before an optimization",
        description="Optimize the table after this many written rows.",
        default=1000,
        min=OPTIMIZE_ROWS_FLOOR,
        required=True,
    )
