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


SRC = Path(__file__).resolve().parents[2] / "src"
#: Writing the build marker: a ready marker is written in catalog.build only,
#: where every write of ready also purges the page cache.
SAVERS = {
    "collective.lancedb.catalog.build",
    "collective.lancedb.catalog.replace",
    "collective.lancedb.catalog.uninstall",
}


def saves_the_marker(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "save"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "build_store"
        ):
            lines.append(node.lineno)
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "collective.lancedb.catalog.build_store"
            and any(alias.name == "save" for alias in node.names)
        ):
            lines.append(node.lineno)
    return lines


def test_only_the_build_seam_writes_the_marker() -> None:
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        if dotted in SAVERS:
            continue
        lines = saves_the_marker(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            problems.append(f"{dotted}: {lines}")
    assert not problems


def test_the_marker_gate_sees_a_save() -> None:
    tree = ast.parse(
        "build_store.save(site, m)\n"
        "from collective.lancedb.catalog.build_store import save"
    )
    assert sorted(saves_the_marker(tree)) == [1, 2]
