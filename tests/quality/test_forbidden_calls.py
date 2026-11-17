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
    "uuidToObject": "traverses by name and can return an acquired namesake",
}

_MAINTENANCE = {"collective.lancedb.backend.maintenance"}

# name -> modules (dotted) allowed to use it
RESTRICTED: dict[str, set[str]] = {
    # Not filtering on the ACL or the dates must be said by name, and only
    # where it is allowed.
    "UNRESTRICTED": {
        "collective.lancedb.backend.predicate",
        "collective.lancedb.backend.fake",
    },
    "ANY_TIME": {
        "collective.lancedb.backend.predicate",
        "collective.lancedb.backend.fake",
    },
    # The maintenance steps run in one module, which refreshes the cached
    # handles afterwards.
    "optimize": _MAINTENANCE,
    "optimize_indices": _MAINTENANCE,
    "compact_files": _MAINTENANCE,
    "cleanup_old_versions": _MAINTENANCE,
    "to_lance": _MAINTENANCE,
    # Searches reach LanceDB through the gate that checks the index's state.
    "open_for_search": {"collective.lancedb.site", "collective.lancedb.catalog.gate"},
    # Objects are found by uid in one place, which checks the uid it got.
    "uuidToPhysicalPath": {"collective.lancedb.indexing.plone"},
    # Text leaves the backend only for results that passed authorization.
    "fetch_texts": {
        "collective.lancedb.backend.interfaces",
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.fake",
        "collective.lancedb.search.service",
    },
    # Physical deletion leaves no tombstone; ordinary deletes are tombstones.
    "delete_rows": {
        "collective.lancedb.backend.interfaces",
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.fake",
    },
}

# imported package -> modules allowed to import it
IMPORTS: dict[str, set[str]] = {
    "lancedb": {
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.maintenance",
        "collective.lancedb.backend.fts",
    },
    "lance": _MAINTENANCE,
}

# Modules that may pass a string they built to where() or prefilter:
# filters come from compile_predicate.
FILTER_BUILDERS = {
    "collective.lancedb.backend.predicate",
    "collective.lancedb.backend.embedded",
}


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


@pytest.mark.parametrize(
    ("module", "path"),
    list(modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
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


def imported_packages(tree: ast.AST) -> Iterator[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module.split(".")[0], node.lineno


@pytest.mark.parametrize(
    ("module", "path"),
    list(modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_restricted_imports(module: str, path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems = [
        f"{path.name}:{line}: imports {package} (reserved for {IMPORTS[package]})"
        for package, line in imported_packages(tree)
        if package in IMPORTS and module not in IMPORTS[package]
    ]
    assert not problems, "\n".join(problems)


def _is_built_string(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr | ast.BinOp) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


@pytest.mark.parametrize(
    ("module", "path"),
    list(modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_filters_come_from_compile_predicate(module: str, path: Path) -> None:
    if module in FILTER_BUILDERS:
        return
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_where = isinstance(node.func, ast.Attribute) and node.func.attr == "where"
        if (is_where and node.args and _is_built_string(node.args[0])) or any(
            keyword.arg == "prefilter" and _is_built_string(keyword.value)
            for keyword in node.keywords
        ):
            problems.append(f"{path.name}:{node.lineno}: a filter string built here")
    assert not problems, "\n".join(problems)
