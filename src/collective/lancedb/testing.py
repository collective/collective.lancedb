"""Test layers for collective.lancedb."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import gettempdir

from plone.app.testing import PLONE_FIXTURE
from plone.app.testing import FunctionalTesting
from plone.app.testing import IntegrationTesting
from plone.app.testing import PloneSandboxLayer
from plone.app.testing import applyProfile

import collective.lancedb
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings


class CollectiveLancedbLayer(PloneSandboxLayer):
    defaultBases = (PLONE_FIXTURE,)

    def setUp(self) -> None:
        # The default role is writer: requests published in tests would
        # start a worker that writes under the client home. Tests that need
        # a worker or a backend set them up themselves.
        self._settings = ExitStack()
        self._settings.enter_context(
            use_settings(
                Settings(role=Role.NONE, uri=None, client_home=Path(gettempdir()))
            )
        )
        super().setUp()

    def tearDown(self) -> None:
        super().tearDown()
        self._settings.close()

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
