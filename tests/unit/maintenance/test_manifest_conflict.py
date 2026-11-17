"""Two transactions writing the manifest at once: the later commit fails.

FileStorage resolves conflicts as in production, so a type with conflict
resolution would merge the two writes here. The restart racing with the
worker's clearing of ``fresh_pending`` relies on the failure.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import transaction
from persistent.mapping import PersistentMapping
from ZODB import DB
from ZODB.FileStorage import FileStorage
from ZODB.POSException import ConflictError
from zope.annotation.interfaces import IAnnotations

from collective.lancedb.maintenance import manifest
from collective.lancedb.maintenance.manifest import MANIFEST_KEY

from .conftest import make_site


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    found = DB(FileStorage(str(tmp_path / "Data.fs")))
    connection = found.open()
    site = make_site()
    manifest.create_mappings(site)
    connection.root()["plone"] = site
    manifest.record_first_build(site)
    manifest.record_restart(site)  # fresh_pending is true, active is 2
    transaction.commit()
    connection.close()
    yield found
    found.close()


def opened(db: Any) -> tuple[Any, Any]:
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    manager.begin()
    return manager, connection.root()["plone"]


def race(
    db: Any, first: Callable[[Any], object], second: Callable[[Any], object]
) -> manifest.ManifestRecord:
    """Both start from the same state; ``first`` commits, then ``second``."""
    manager_1, site_1 = opened(db)
    manager_2, site_2 = opened(db)
    first(site_1)
    second(site_2)
    manager_1.commit()
    with pytest.raises(ConflictError):
        manager_2.commit()
    manager_2.abort()
    manager, site = opened(db)
    found = manifest.read(site)
    manager.abort()
    assert found is not None
    return found


def restart(site: Any) -> object:
    return manifest.record_restart(site)


def clear(site: Any) -> object:
    manifest.clear_fresh_pending(site)
    return None


def switch(site: Any) -> object:
    manifest.record_switch(site, manifest.allocate_seq(site), now=1.0)
    return None


def test_manifest_mapping_has_no_conflict_resolution(db: Any) -> None:
    manager, site = opened(db)
    mapping = IAnnotations(site)[MANIFEST_KEY]
    manager.abort()
    assert type(mapping) is PersistentMapping
    assert not hasattr(mapping, "_p_resolveConflict")


def test_concurrent_restart_and_clear_fresh_pending_conflict(db: Any) -> None:
    found = race(db, restart, clear)
    # The restart's values stay: a new target that is still to be made.
    assert (found.active, found.fresh_pending, found.last_seq) == (3, True, 3)


def test_concurrent_clear_fresh_pending_and_restart_conflict(db: Any) -> None:
    found = race(db, clear, restart)
    assert (found.active, found.fresh_pending, found.last_seq) == (2, False, 2)


def test_concurrent_switch_and_restart_conflict(db: Any) -> None:
    found = race(db, switch, restart)
    assert (found.active, found.previous, found.last_seq) == (3, 2, 3)
    found = race(db, restart, switch)
    assert (found.active, found.previous, found.fresh_pending) == (4, 0, True)
