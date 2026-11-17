"""Quality gates checked on the source tree.

FORBIDDEN lists names that no module under src/ may use (as a call, an
attribute or a keyword argument). RESTRICTED lists names that only the
named modules may use; it grows as the features that need them arrive.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"

# name -> reason
FORBIDDEN: dict[str, str] = {
    "unrestrictedSearchResults": "results must go through the restricted catalog",
    "delete_unverified": "can delete files of a concurrent write",
}

# name -> modules (dotted) allowed to use it
RESTRICTED: dict[str, set[str]] = {}


def used_names(tree: ast.AST) -> Iterator[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            yield node.attr, node.lineno
        elif isinstance(node, ast.Name):
            yield node.id, node.lineno
        elif isinstance(node, ast.keyword) and node.arg is not None:
            yield node.arg, node.value.lineno
        elif isinstance(node, ast.alias):
            yield node.name.rsplit(".", 1)[-1], getattr(node, "lineno", 0)


def modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        yield dotted.removesuffix(".__init__"), path


def test_there_are_modules_to_check() -> None:
    assert any(name == "collective.lancedb" for name, _ in modules())


@pytest.mark.parametrize(("module", "path"), list(modules()), ids=lambda v: str(v))
def test_forbidden_and_restricted_names(module: str, path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems = []
    for name, line in used_names(tree):
        if name in FORBIDDEN:
            problems.append(f"{path.name}:{line}: {name} ({FORBIDDEN[name]})")
        allowed = RESTRICTED.get(name)
        if allowed is not None and module not in allowed:
            problems.append(f"{path.name}:{line}: {name} is reserved for {allowed}")
    assert not problems, "\n".join(problems)
