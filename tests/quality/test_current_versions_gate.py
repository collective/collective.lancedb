"""Every read of rows for a search checks the current versions (spec 11 R-7).

The reads that return matched rows or texts take the current versions as a
required argument: every call under src/ must pass ``current=``. The
vector search's chunk hits are used in one module, which checks each hit
before the hits of a document are put together. Only
``collective.lancedb.security.current`` decides which rows are accepted.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"

#: Reads that return rows to match or to show.
CHECKED_READS = frozenset({"match_uids", "fetch_texts"})
#: Where the vector search's hits may be used, and the backend layer that
#: hands them on.
VECTOR_HITS_USED_IN = frozenset(
    {
        "collective.lancedb.vector.search",
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.fake",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.interfaces",
    }
)


def modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        yield dotted.removesuffix(".__init__"), ast.parse(path.read_text())


def calls(tree: ast.Module) -> Iterator[ast.Call]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            yield node


def test_every_row_read_passes_the_current_versions() -> None:
    missing = [
        f"{name}:{call.lineno} {call.func.attr}"  # type: ignore[attr-defined]
        for name, tree in modules()
        for call in calls(tree)
        if call.func.attr in CHECKED_READS  # type: ignore[attr-defined]
        and not any(keyword.arg == "current" for keyword in call.keywords)
    ]
    assert missing == []


def test_vector_hits_are_used_where_they_are_checked() -> None:
    used = {
        name
        for name, tree in modules()
        for call in calls(tree)
        if call.func.attr == "search_vector"  # type: ignore[attr-defined]
    }
    assert used <= VECTOR_HITS_USED_IN


def test_only_one_class_decides_which_rows_are_accepted() -> None:
    deciders = [
        f"{name}.{node.name}"
        for name, tree in modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(item, ast.FunctionDef) and item.name == "accepts"
            for item in node.body
        )
    ]
    assert deciders == ["collective.lancedb.security.current.CurrentVersions"]
