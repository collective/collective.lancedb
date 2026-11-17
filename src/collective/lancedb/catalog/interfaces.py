"""The marker interface of the full-text index type."""

from __future__ import annotations

from zope.interface import Interface


class ILanceTextIndex(Interface):
    """A catalog index that asks LanceDB for its matches."""
