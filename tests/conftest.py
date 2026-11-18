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


#: What the worker's side calls in vector/vectorize.py (spec 09 6.3).
VECTORIZE_SEAMS = ("after_apply", "tick", "preload_if_enabled", "request_rebuild")


def _vectorize_ready() -> bool:
    import importlib

    try:
        module = importlib.import_module("collective.lancedb.vector.vectorize")
    except ModuleNotFoundError as exc:
        if exc.name != "collective.lancedb.vector.vectorize":
            raise
        return False
    return all(hasattr(module, name) for name in VECTORIZE_SEAMS)


_STAND_IN_VECTORIZE = not _vectorize_ready()


@pytest.fixture(autouse=True)
def vectorize_stand_in() -> Iterator[Any]:
    """Until vector/vectorize.py has the functions the worker calls, the
    Plone session's lookup returns a fresh stand-in that records the calls,
    for each test. None once the module has them.

    Only the session's lookup is replaced, not the module: tests of the
    module itself keep the real one. Not through ``monkeypatch``: an
    autouse fixture that asks for it makes it start before the Plone
    layers, so its undo (with the tests' own patches of persistent tools)
    would run after their connection closed.
    """
    if not _STAND_IN_VECTORIZE:
        yield None
        return
    from tests.vectorize_stand_in import StandIn

    from collective.lancedb.indexing import plone

    stand_in = StandIn()
    original = plone._vectorize
    plone._vectorize = lambda: stand_in
    try:
        yield stand_in
    finally:
        plone._vectorize = original
