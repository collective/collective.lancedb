"""Shared pytest configuration.

Only fixtures that every supported pytest-plone version provides are used:
the layer fixtures made by ``fixtures_factory``. Everything else is built
from the layer resources (``portal``, ``request``) in the tests.
"""

from pytest_plone import fixtures_factory

from collective.lancedb.testing import FUNCTIONAL_TESTING
from collective.lancedb.testing import INTEGRATION_TESTING

pytest_plugins = ["pytest_plone"]

globals().update(
    fixtures_factory(
        (
            (FUNCTIONAL_TESTING, "functional"),
            (INTEGRATION_TESTING, "integration"),
        )
    )
)
