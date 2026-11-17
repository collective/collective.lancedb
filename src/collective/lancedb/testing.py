"""Test layers for collective.lancedb."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from tempfile import gettempdir
from typing import Any

from plone.app.testing import PLONE_FIXTURE
from plone.app.testing import FunctionalTesting
from plone.app.testing import IntegrationTesting
from plone.app.testing import PloneSandboxLayer
from plone.app.testing import applyProfile
from plone.testing import zope as z2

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
        import plone.restapi

        # The add-on replaces and adds REST services of plone.restapi.
        self.loadZCML(package=plone.restapi)
        self.loadZCML(package=collective.lancedb)
        # Runs the package's initialize: the index type's meta type.
        z2.installProduct(app, "collective.lancedb")

    def tearDownZope(self, app: object) -> None:
        z2.uninstallProduct(app, "collective.lancedb")

    def setUpPloneSite(self, portal: object) -> None:
        # Installing replaces SearchableText, which a process whose role is
        # none refuses: the profile is applied as a writer, then the role
        # goes back to none.
        with use_settings(
            Settings(role=Role.WRITER, uri=None, client_home=Path(gettempdir()))
        ):
            applyProfile(portal, "collective.lancedb:default")


FIXTURE = CollectiveLancedbLayer()

INTEGRATION_TESTING = IntegrationTesting(
    bases=(FIXTURE,), name="CollectiveLancedbLayer:IntegrationTesting"
)
FUNCTIONAL_TESTING = FunctionalTesting(
    bases=(FIXTURE,), name="CollectiveLancedbLayer:FunctionalTesting"
)


class ConflictTesting(FunctionalTesting):
    """Functional tests whose changes go to a FileStorage.

    The usual test storage keeps changes in a MappingStorage, which resolves
    no conflicts; on FileStorage, BTrees resolve concurrent changes as in
    production, so concurrency between edits and the worker can be tested.
    """

    def testSetUp(self) -> None:
        from plone.testing import zodb

        original = zodb.stackDemoStorage
        self._directory = TemporaryDirectory()
        directory = self._directory.name

        def stack(db: Any = None, name: Any = None) -> Any:
            from ZODB.DB import DB
            from ZODB.DemoStorage import DemoStorage
            from ZODB.FileStorage import FileStorage

            changes = FileStorage(f"{directory}/changes.fs")
            return DB(DemoStorage(name=name, base=db.storage, changes=changes))

        zodb.stackDemoStorage = stack
        try:
            super().testSetUp()
        finally:
            zodb.stackDemoStorage = original

    def testTearDown(self) -> None:
        super().testTearDown()
        self._directory.cleanup()


CONFLICT_FUNCTIONAL_TESTING = ConflictTesting(
    bases=(FIXTURE,), name="CollectiveLancedbLayer:ConflictTesting"
)
