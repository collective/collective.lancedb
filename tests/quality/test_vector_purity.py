"""The model-free modules import no Plone and no embedding library."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "collective" / "lancedb"
#: embedding/provider.py is not listed: it is the one module that may import
#: the embedding library, inside functions.
PURE = [
    "embedding/contract.py",
    "embedding/fake.py",
    "embedding/interfaces.py",
    "embedding/models.py",
    "vector/availability.py",
    "vector/cache.py",
    "vector/chunker.py",
    "vector/hybrid.py",
    "vector/rerank.py",
    "vector/search.py",
    "vector/service.py",
]
FORBIDDEN = (
    "plone",
    "Products",
    "zope",
    "Zope2",
    "OFS",
    "fastembed",
    "onnxruntime",
    "tokenizers",
    "numpy",
    "lancedb",
    "pyarrow",
)


def imported_modules(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports are not used here"
            names.add(node.module or "")
    return names


@pytest.mark.parametrize("name", PURE)
def test_pure_modules_import_no_framework(name: str) -> None:
    modules = imported_modules(PACKAGE / name)
    assert modules, name
    for module in modules:
        assert module.split(".")[0] not in FORBIDDEN, (name, module)


#: Modules of this package that import Zope themselves: a pure module that
#: imported one would import Zope through it, which the check of the first
#: name above cannot see.
NOT_PURE = ("collective.lancedb.interfaces", "collective.lancedb.search.rerank")


def imported_names(path: Path) -> set[str]:
    """The full names imported, ``from a import b`` giving both ``a`` and
    ``a.b`` (``b`` may be a module)."""
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


@pytest.mark.parametrize("name", PURE)
def test_pure_modules_import_no_module_that_imports_zope(name: str) -> None:
    for module in imported_names(PACKAGE / name):
        assert module not in NOT_PURE, (name, module)


@pytest.mark.parametrize(
    "source",
    [
        "import collective.lancedb.interfaces",
        "from collective.lancedb.interfaces import IHybridReranker",
        "from collective.lancedb import interfaces",
    ],
)
def test_every_form_of_importing_interfaces_is_seen(
    source: str, tmp_path: Path
) -> None:
    path = tmp_path / "module.py"
    path.write_text(source + "\n", encoding="utf-8")
    assert imported_names(path) & set(NOT_PURE)


def test_the_hook_is_public_from_interfaces() -> None:
    from collective.lancedb import interfaces
    from collective.lancedb.vector import rerank

    assert interfaces.RerankQuery is rerank.RerankQuery
    assert interfaces.RerankCandidate is rerank.RerankCandidate
    assert interfaces.IHybridReranker.__module__ == "collective.lancedb.interfaces"


def test_provider_imports_no_embedding_library_at_module_level() -> None:
    tree = ast.parse((PACKAGE / "embedding" / "provider.py").read_text("utf-8"))
    for node in tree.body:
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            assert name.split(".")[0] not in FORBIDDEN, name


SRC = PACKAGE.parents[1]
PROVIDER = PACKAGE / "embedding" / "provider.py"
LIBRARY = ("fastembed", "onnxruntime", "tokenizers")


def _sources() -> list[Path]:
    paths = sorted(SRC.rglob("*.py"))
    assert PROVIDER in paths
    return paths


def test_only_the_provider_imports_the_embedding_library() -> None:
    for path in _sources():
        if path == PROVIDER:
            continue
        for module in imported_modules(path):
            assert module.split(".")[0] not in LIBRARY, (path.name, module)


def test_only_the_provider_registers_models() -> None:
    for path in _sources():
        if path != PROVIDER:
            assert "add_custom_model" not in path.read_text("utf-8"), path.name


def test_no_cache_directory_is_passed_to_the_library() -> None:
    # The library reads FASTEMBED_CACHE_PATH only when it is given none.
    for path in _sources():
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.keyword):
                assert node.arg != "cache_dir", path.name
