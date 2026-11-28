"""LanceDB-backed full-text search for Plone."""

from typing import Any


def initialize(context: Any) -> None:
    """Register the full-text index type with Zope, so that the catalog and
    GenericSetup can create it from its meta type."""
    from collective.lancedb.catalog import index

    context.registerClass(
        index.LanceTextIndex,
        permission="Add Pluggable Index",
        constructors=(
            index.manage_addLanceTextIndexForm,
            index.manage_addLanceTextIndex,
        ),
        visibility=None,
    )
