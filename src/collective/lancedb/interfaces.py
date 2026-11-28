"""Interfaces of collective.lancedb."""

from zope.publisher.interfaces.browser import IDefaultBrowserLayer


class ICollectiveLancedbLayer(IDefaultBrowserLayer):
    """Marker interface for the browser layer of this add-on."""
