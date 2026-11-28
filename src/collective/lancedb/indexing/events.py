"""Events of the index's life."""

from __future__ import annotations

from zope.interface import Attribute
from zope.interface import Interface
from zope.interface import implementer


class IBuildFinished(Interface):
    """The build of a site's whole index finished; sent inside the tick's
    transaction, before its commit."""

    site_id = Attribute("The site's id (its physical path)")


@implementer(IBuildFinished)
class BuildFinished:
    def __init__(self, site_id: str) -> None:
        self.site_id = site_id
