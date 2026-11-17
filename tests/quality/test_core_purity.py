"""The worker's core does not depend on Plone (spec 02, 2).

These modules run in the worker's thread outside a request and are tested
without a Plone site; only ZODB, zope.annotation and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.quality.test_backend_purity import FORBIDDEN_PREFIXES
from tests.quality.test_backend_purity import PACKAGE
from tests.quality.test_backend_purity import imports

CORE = [
    PACKAGE / name
    for name in (
        "config.py",
        "compat.py",
        "store.py",
        "indexing/outbox.py",
        "indexing/lease.py",
        "indexing/state.py",
        "indexing/worker.py",
        "indexing/recovery.py",
        "indexing/signals.py",
    )
]


def test_core_modules_exist() -> None:
    assert all(path.exists() for path in CORE)


@pytest.mark.parametrize("path", CORE, ids=lambda path: path.name)
def test_core_modules_do_not_import_plone(path: Path) -> None:
    bad = [
        name
        for name in imports(path)
        if name == "zope.component"
        or name.startswith("zope.component.")
        or name.split(".")[0] in FORBIDDEN_PREFIXES
        # The Plone glue is indexing/plone.py; the core never reaches it.
        or name == "collective.lancedb.indexing.plone"
    ]
    assert not bad, f"{path.name} imports {bad}"
