"""The build marker's transitions are pure: they import neither Plone nor
Zope, so they are tested without a site."""

from __future__ import annotations

import ast
from pathlib import Path

PURE = (
    Path(__file__).resolve().parents[2]
    / "src/collective/lancedb/catalog/build_state.py"
)
FORBIDDEN = {
    "plone",
    "Products",
    "zope",
    "Zope2",
    "OFS",
    "lancedb",
    "lance",
    "transaction",
}


def test_build_state_imports_neither_plone_nor_zope() -> None:
    tree = ast.parse(PURE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imported.add(node.module.split(".")[0])
    assert not imported & FORBIDDEN
