"""Test layers for collective.lancedb."""

from plone.app.testing import PLONE_FIXTURE
from plone.app.testing import FunctionalTesting
from plone.app.testing import IntegrationTesting
from plone.app.testing import PloneSandboxLayer
from plone.app.testing import applyProfile

import collective.lancedb


class CollectiveLancedbLayer(PloneSandboxLayer):
    defaultBases = (PLONE_FIXTURE,)

    def setUpZope(self, app: object, configurationContext: object) -> None:
        self.loadZCML(package=collective.lancedb)

    def setUpPloneSite(self, portal: object) -> None:
        applyProfile(portal, "collective.lancedb:default")


FIXTURE = CollectiveLancedbLayer()

INTEGRATION_TESTING = IntegrationTesting(
    bases=(FIXTURE,), name="CollectiveLancedbLayer:IntegrationTesting"
)
FUNCTIONAL_TESTING = FunctionalTesting(
    bases=(FIXTURE,), name="CollectiveLancedbLayer:FunctionalTesting"
)
