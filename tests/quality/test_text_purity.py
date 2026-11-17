"""Gates for the text package.

The text modules are tested without Plone and without LanceDB, so they
import neither. Matching depends on one normalization, so only the
normalize module may call the Unicode normalization and case folding.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
TEXT = SRC / "collective" / "lancedb" / "text"
FORBIDDEN_TOP_LEVEL = {"lancedb", "lance", "Products", "plone", "zope", "Zope2", "OFS"}
NORMALIZER = "collective.lancedb.text.normalize"
NORMALIZING = {"normalize", "is_normalized"}


def top_level_imports(tree: ast.AST) -> Iterator[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module.split(".")[0], node.lineno


def text_modules() -> list[Path]:
    return sorted(TEXT.glob("*.py"))


def test_there_are_text_modules() -> None:
    assert any(path.name == "normalize.py" for path in text_modules())


@pytest.mark.parametrize("path", text_modules(), ids=lambda path: path.name)
def test_text_modules_import_neither_plone_nor_lancedb(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad = [
        f"{path.name}:{line}: {name}"
        for name, line in top_level_imports(tree)
        if name in FORBIDDEN_TOP_LEVEL
    ]
    assert not bad, "\n".join(bad)


def normalizing_calls(tree: ast.AST) -> Iterator[int]:
    """Lines that call casefold() or unicodedata's normalize()."""
    for node in ast.walk(tree):
        casefold = isinstance(node, ast.Attribute) and node.attr == "casefold"
        attribute = (
            isinstance(node, ast.Attribute)
            and node.attr in NORMALIZING
            and isinstance(node.value, ast.Name)
            and node.value.id == "unicodedata"
        )
        imported = (
            isinstance(node, ast.ImportFrom)
            and node.module == "unicodedata"
            and any(alias.name in NORMALIZING for alias in node.names)
        )
        if casefold or attribute or imported:
            yield getattr(node, "lineno", 0)


def src_modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        yield dotted.removesuffix(".__init__"), path


@pytest.mark.parametrize(
    ("module", "path"),
    list(src_modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_only_the_normalize_module_normalizes(module: str, path: Path) -> None:
    if module == NORMALIZER:
        return
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = list(normalizing_calls(tree))
    assert not lines, f"{path.name} normalizes text at lines {lines}"


def test_the_gate_sees_a_normalizing_call() -> None:
    tree = ast.parse(
        "import unicodedata\nunicodedata.normalize('NFC', s)\ns.casefold()"
    )
    assert list(normalizing_calls(tree)) == [2, 3]
