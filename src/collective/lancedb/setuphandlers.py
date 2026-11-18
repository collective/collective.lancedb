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
    """Create the outbox and the writer's state, before any edit records
    work, and replace SearchableText with the full-text index."""
    from collective.lancedb.catalog.replace import replace_searchable_text
    from collective.lancedb.indexing.outbox import ensure_outbox
    from collective.lancedb.indexing.state import ensure_writer_state
    from collective.lancedb.maintenance.manifest import create_mappings

    site = _site(context)
    ensure_outbox(site)
    ensure_writer_state(site)
    # Made here, never on first use: concurrent first writes would conflict.
    create_mappings(site)
    _create_vector_state(site)
    replace_searchable_text(site)


def _create_vector_state(site: Any) -> None:
    """The state of the site's chunks (spec 09 6.2), when it is missing.

    It needs neither the extra nor the setting: documents written before
    vector search is turned on are noted in it once it was turned on once.
    """
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.vector import state

    annotations = IAnnotations(site)
    if state.KEY not in annotations:
        annotations[state.KEY] = state.new_record()


def uninstall(context: Any) -> None:
    """Put back the plain SearchableText index, and remove the outbox and
    the writer's state. Allowed in any role: it is the way back to Plone's
    own search."""
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.catalog.uninstall import restore_plain_index
    from collective.lancedb.indexing.outbox import OUTBOX_KEY
    from collective.lancedb.indexing.state import WRITER_STATE_KEY
    from collective.lancedb.maintenance.manifest import remove_mappings
    from collective.lancedb.vector.state import KEY as VECTOR_STATE_KEY

    site = _site(context)
    restore_plain_index(site)
    annotations = IAnnotations(site)
    annotations.pop(OUTBOX_KEY, None)
    annotations.pop(WRITER_STATE_KEY, None)
    remove_mappings(site)
    annotations.pop(VECTOR_STATE_KEY, None)
