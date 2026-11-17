"""Install and uninstall handlers."""

from Products.CMFPlone.interfaces import INonInstallable
from zope.interface import implementer


@implementer(INonInstallable)
class HiddenProfiles:
    def getNonInstallableProfiles(self) -> list[str]:
        """Hide the uninstall profile from the add-on control panel."""
        return ["collective.lancedb:uninstall"]


def post_install(context: object) -> None:
    """Post install script (nothing to do yet)."""


def uninstall(context: object) -> None:
    """Uninstall script (nothing to do yet)."""
