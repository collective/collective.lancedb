"""Install and uninstall handlers."""

from typing import Any

from Acquisition import aq_chain
from Acquisition import aq_inner
from plone.base.interfaces import INonInstallable
from Products.CMFCore.interfaces import ISiteRoot
from zope.interface import implementer


@implementer(INonInstallable)
class HiddenProfiles:
    def getNonInstallableProfiles(self) -> list[str]:
        """Hide the uninstall profile from the add-on control panel."""
        return ["collective.lancedb:uninstall"]


def _site(tool: Any) -> Any:
    # Profile handlers receive the setup tool; the site is its container.
    for item in aq_chain(aq_inner(tool)):
        if ISiteRoot.providedBy(item):
            return item
    raise LookupError("the setup tool is not inside a site")


def post_install(context: Any) -> None:
    """Create the outbox, before any edit records work in it."""
    from collective.lancedb.indexing.outbox import ensure_outbox

    ensure_outbox(_site(context))


def uninstall(context: Any) -> None:
    """Remove the outbox."""
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.indexing.outbox import OUTBOX_KEY

    IAnnotations(_site(context)).pop(OUTBOX_KEY, None)
