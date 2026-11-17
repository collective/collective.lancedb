"""``bind_store(mode="new")`` is passed in one place: the Plone side's
``bind_new_store``, which restarts the builds in the same transaction
(spec 02, 7.1)."""

from __future__ import annotations

import ast

from tests.quality.test_forbidden_calls import modules

ALLOWED = {"collective.lancedb.indexing.plone"}


def _passes_new(node: ast.Call) -> bool:
    name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
    if name != "bind_store":
        return False
    return any(
        keyword.arg == "mode"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == "new"
        for keyword in node.keywords
    )


def test_mode_new_is_only_passed_by_bind_new_store() -> None:
    found = {}
    for module, path in modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        lines = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _passes_new(node)
        ]
        if lines:
            found[module] = lines
    assert set(found) == ALLOWED, found
