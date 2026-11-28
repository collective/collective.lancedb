"""Gates for the snippet package.

The snippet modules import neither Plone nor LanceDB. Only the markup
module may build strings holding HTML tags, so that every piece of user
content that becomes HTML is escaped in one place.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
SNIPPET = SRC / "collective" / "lancedb" / "snippet"
FORBIDDEN_TOP_LEVEL = {"lancedb", "lance", "Products", "plone", "zope", "Zope2", "OFS"}
MARKUP = "collective.lancedb.snippet.markup"
TAG = re.compile(r"<\s*/?\s*[A-Za-z][A-Za-z0-9]*(\s[^<>]*)?/?>")


def snippet_modules() -> list[Path]:
    return sorted(SNIPPET.glob("*.py"))


def test_there_are_snippet_modules() -> None:
    assert any(path.name == "markup.py" for path in snippet_modules())


@pytest.mark.parametrize("path", snippet_modules(), ids=lambda path: path.name)
def test_snippet_modules_import_neither_plone_nor_lancedb(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module]
        bad.extend(name for name in names if name.split(".")[0] in FORBIDDEN_TOP_LEVEL)
    assert not bad, f"{path.name} imports {bad}"


def docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def tag_strings(tree: ast.AST) -> Iterator[int]:
    skip = docstrings(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
            and TAG.search(node.value)
        ):
            yield node.lineno


def src_modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        yield dotted.removesuffix(".__init__"), path


@pytest.mark.parametrize(
    ("module", "path"),
    list(src_modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_only_markup_builds_html_tags(module: str, path: Path) -> None:
    if module == MARKUP:
        return
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = list(tag_strings(tree))
    assert not lines, f"{path.name} builds HTML tags at lines {lines}"


def test_the_gate_sees_a_tag_string() -> None:
    tree = ast.parse('"""<b>doc</b>"""\nx = "<mark>"\ny = f"<b>{x}</b>"\nz = "a < b"')
    assert sorted(set(tag_strings(tree))) == [2, 3]


def test_markup_builds_tags() -> None:
    tree = ast.parse((SNIPPET / "markup.py").read_text(encoding="utf-8"))
    assert list(tag_strings(tree)), "the gate would not see the mark tags"
