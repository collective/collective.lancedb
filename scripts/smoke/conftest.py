"""A Plone site for the smoke test of an installed wheel.

The ZCML of the add-on is loaded, but the profile is not applied: the test
installs it the way an administrator does.
"""

from __future__ import annotations

from typing import Any

from plone.app.testing import PLONE_FIXTURE
from plone.app.testing import FunctionalTesting
from plone.app.testing import PloneSandboxLayer
from plone.testing import zope as z2
from pytest_plone import fixtures_factory


class SmokeLayer(PloneSandboxLayer):
    defaultBases = (PLONE_FIXTURE,)

    def setUpZope(self, app: Any, configurationContext: Any) -> None:
        import collective.lancedb
        import plone.restapi

        self.loadZCML(package=plone.restapi)
        self.loadZCML(package=collective.lancedb)
        z2.installProduct(app, "collective.lancedb")

    def tearDownZope(self, app: Any) -> None:
        z2.uninstallProduct(app, "collective.lancedb")


SMOKE = FunctionalTesting(bases=(SmokeLayer(),), name="SmokeLayer:Functional")

pytest_plugins = ["pytest_plone"]

globals().update(fixtures_factory(((SMOKE, "functional"),)))
