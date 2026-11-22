"""Shared pytest configuration.

Only fixtures that every supported pytest-plone version provides are used:
the layer fixtures made by ``fixtures_factory``. Everything else is built
from the layer resources (``portal``, ``request``) in the tests.
"""

import importlib
import sys
from collections.abc import Callable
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


def drifted_modules() -> list[str]:
    """The add-on's modules that their package no longer names: a test took
    a module out of sys.modules and imported it again, and its package kept
    the new copy. Code that imports ``from package import module`` would
    then use another module than the one tests patch."""
    found = []
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith("collective.lancedb."):
            continue
        parent, _, child = name.rpartition(".")
        package = sys.modules.get(parent)
        if package is not None and getattr(package, child, module) is not module:
            found.append(name)
    return sorted(found)


@pytest.fixture(autouse=True)
def modules_stay_whole() -> Iterator[None]:
    """After each test (and the undoing of its monkeypatch), every module of
    the add-on is the one its package names."""
    yield
    drifted = drifted_modules()
    assert not drifted, f"modules left out of step with their package: {drifted}"


@pytest.fixture
def reimport(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[Any]]:
    """Import modules afresh for one test: they are taken out of sys.modules
    and imported again, and both sys.modules and the attributes of their
    packages are put back afterwards."""

    def run(*names: str) -> list[Any]:
        for name in names:
            parent, _, child = name.rpartition(".")
            package = sys.modules.get(parent)
            if package is not None and hasattr(package, child):
                # Recorded so that the undo gives the package its module back.
                monkeypatch.setattr(package, child, getattr(package, child))
            monkeypatch.delitem(sys.modules, name, raising=False)
        return [importlib.import_module(name) for name in names]

    return run


@pytest.fixture
def site_search_counts() -> Iterator[None]:
    """Start from no counts of the search page's hybrid ranking (they are
    kept for the whole process)."""
    from collective.lancedb.vector import service

    def clear() -> None:
        with service._site_search_lock:
            service._site_search_answered[0] = 0
            service._site_search_fallbacks.clear()

    clear()
    yield
    clear()
