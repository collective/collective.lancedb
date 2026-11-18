"""Shared pytest configuration.

Only fixtures that every supported pytest-plone version provides are used:
the layer fixtures made by ``fixtures_factory``. Everything else is built
from the layer resources (``portal``, ``request``) in the tests.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pytest_plone import fixtures_factory

from collective.lancedb.testing import CONFLICT_FUNCTIONAL_TESTING
from collective.lancedb.testing import FUNCTIONAL_TESTING
from collective.lancedb.testing import INTEGRATION_TESTING

pytest_plugins = ["pytest_plone"]

globals().update(
    fixtures_factory(
        (
            (FUNCTIONAL_TESTING, "functional"),
            (CONFLICT_FUNCTIONAL_TESTING, "conflict"),
            (INTEGRATION_TESTING, "integration"),
        )
    )
)


@pytest.fixture
def file_db(tmp_path: Path) -> Iterator[Any]:
    """A ZODB on a FileStorage: unlike MappingStorage, it resolves conflicts,
    so concurrent transactions behave as in production."""
    from ZODB import DB
    from ZODB.FileStorage import FileStorage

    db = DB(FileStorage(str(tmp_path / "Data.fs")))
    yield db
    db.close()
