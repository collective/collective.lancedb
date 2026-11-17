"""The backend and the generations do not depend on Plone.

They are tested without a Plone site, and the worker's core uses them
outside a request.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "collective" / "lancedb"
PURE = [*sorted((PACKAGE / "backend").glob("*.py")), PACKAGE / "generation.py"]
FORBIDDEN_PREFIXES = ("plone", "Products", "zope.component", "Zope2", "OFS")


def imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.append(node.module)
    return found


def test_there_are_backend_modules() -> None:
    assert any(path.name == "embedded.py" for path in PURE)


@pytest.mark.parametrize("path", PURE, ids=lambda path: path.name)
def test_backend_modules_do_not_import_plone(path: Path) -> None:
    bad = [
        name
        for name in imports(path)
        if name == "zope.component"
        or name.startswith("zope.component.")
        or name.split(".")[0] in FORBIDDEN_PREFIXES
    ]
    assert not bad, f"{path.name} imports {bad}"
