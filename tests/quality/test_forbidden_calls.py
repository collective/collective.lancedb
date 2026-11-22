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
    # In the search paths, read_tokens alone says "not filtered" (no ACL key
    # in the query) and the two predicate functions alone skip the dates.
    "UNRESTRICTED": {
        "collective.lancedb.backend.predicate",
        "collective.lancedb.backend.fake",
        "collective.lancedb.security.acl",
    },
    "ANY_TIME": {
        "collective.lancedb.backend.predicate",
        "collective.lancedb.backend.fake",
        "collective.lancedb.security.acl",
    },
    # Empty tokens stop before the backend, in these places only.
    "NO_TOKENS": {
        "collective.lancedb.security.acl",
        "collective.lancedb.catalog.index",
    },
    # The one module that touches Plone's private token API, and builds the
    # tokens from the security manager.
    "_listAllowedRolesAndUsers": {"collective.lancedb.security.tokens"},
    "getSecurityManager": {
        "collective.lancedb.security.tokens",
        # The worker's session saves the caller's security manager, runs as
        # the system user and restores it; it builds no search tokens.
        "collective.lancedb.indexing.plone",
        # Whether the user may view a document, before its snippet is made.
        "collective.lancedb.security.view",
    },
    # A brain's object without the security checks: resolved in one place,
    # checked there with the user's security manager, never handed out.
    "_unrestrictedGetObject": {"collective.lancedb.security.view"},
    # Skipping the publication dates, and Plone's rule for who may, in one
    # place; the date index is queried there too.
    "show_inactive": {"collective.lancedb.security.restricted"},
    "allow_inactive": {"collective.lancedb.security.restricted"},
    "_apply_index": {"collective.lancedb.security.restricted"},
    # The catalog has no public lookup from a uid to a record id; only the
    # full-text index reads the UID index's internal mapping.
    "_index": {
        "collective.lancedb.catalog.index",
        # The build walks the UID index for its cursor.
        "collective.lancedb.indexing.plone",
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
    # The chunks table's read handle: vector search only.
    "refresh_extra_table": {
        "collective.lancedb.site",
        "collective.lancedb.vector.service",
    },
    # The process's backend: the worker, the search entrance, the two
    # maintenance modules that read the table's state or check a table, and
    # the vector cache steps that write while holding the writer lease.
    "get_backend": {
        "collective.lancedb.backend.shared",
        "collective.lancedb.indexing.worker",
        "collective.lancedb.site",
        "collective.lancedb.maintenance.status",
        "collective.lancedb.maintenance.actions",
        "collective.lancedb.vector.cache_tools",
    },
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
    # The writer's read of whole rows (text included) is for copying a table
    # in a rebuild and for embedding the bodies (by the worker, or by the
    # cache build from a copy of a directory); searches read text through
    # fetch_texts.
    "read_records": {
        "collective.lancedb.backend.interfaces",
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.fake",
        "collective.lancedb.maintenance.rebuild",
        "collective.lancedb.vector.vectorize",
        "collective.lancedb.vector.cache_tools",
    },
    # The GPU is for the cache build outside Plone; a site's processes embed
    # on the CPU.
    "gpu": {
        "collective.lancedb.embedding.provider",
        "collective.lancedb.vector.cache_tools",
    },
    # Keeping no old version is only for a table nobody reads yet (a table
    # being rebuilt, the output of a cache build).
    "allow_zero_retention": {
        "collective.lancedb.backend.records",
        "collective.lancedb.backend.maintenance",
        "collective.lancedb.maintenance.rebuild",
        "collective.lancedb.vector.cache_tools",
    },
    # The table numbers change in the maintenance package only.
    **{
        name: {
            "collective.lancedb.maintenance.rebuild",
            "collective.lancedb.maintenance.actions",
            "collective.lancedb.maintenance.manifest",
        }
        for name in (
            "record_switch",
            "record_rollback",
            "record_restart",
            "allocate_seq",
        )
    },
    # Physical deletion leaves no tombstone; ordinary deletes are tombstones.
    "delete_rows": {
        "collective.lancedb.backend.interfaces",
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.fake",
    },
}

# name -> module prefixes allowed to call it (other modules may use the name,
# for example as a type)
CALL_RESTRICTED: dict[str, tuple[str, ...]] = {
    # The search paths build their filters in one place.
    "Predicate": (
        "collective.lancedb.backend.",
        "collective.lancedb.security.acl",
    ),
}

# imported package -> modules allowed to import it
IMPORTS: dict[str, set[str]] = {
    "lancedb": {
        "collective.lancedb.backend.embedded",
        "collective.lancedb.backend.readonly",
        "collective.lancedb.backend.maintenance",
        "collective.lancedb.backend.fts",
        # The kind of the approximate index of the vectors, in one module.
        "collective.lancedb.backend.vector_index",
    },
    "lance": _MAINTENANCE,
}

# Modules that may pass a string they built to where() or prefilter:
# filters come from compile_predicate.
FILTER_BUILDERS = {
    "collective.lancedb.backend.predicate",
    "collective.lancedb.backend.embedded",
}


# name -> modules that may hold the name as a string only (never call it):
# the status page's action "optimize" is a request the worker reads.
STRINGS_ALLOWED: dict[str, set[str]] = {
    "optimize": {
        "collective.lancedb.maintenance.actions",
        "collective.lancedb.indexing.worker",
    },
}


def string_names(tree: ast.AST) -> set[tuple[str, int]]:
    return {
        (node.value, node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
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
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A name passed as a string ({"show_inactive": True}).
            yield node.value, node.lineno


def modules() -> Iterator[tuple[str, Path]]:
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        yield dotted.removesuffix(".__init__"), path


_MAINTENANCE_PACKAGE = {
    name for name, _ in modules() if name.startswith("collective.lancedb.maintenance")
}
# The rollback and rebuild tables are named in the maintenance package only,
# and never handed to a search.
RESTRICTED["build_table"] = _MAINTENANCE_PACKAGE
RESTRICTED["previous_table"] = _MAINTENANCE_PACKAGE | {
    # PloneSession.previous_table() returns manifest.previous_table(site);
    # the worker calls it once, to check that a reset never drops the
    # previous table. Neither reads, writes or drops it.
    "collective.lancedb.indexing.plone",
    "collective.lancedb.indexing.worker",
}


def test_there_are_modules_to_check() -> None:
    assert any(name == "collective.lancedb" for name, _ in modules())
    assert "collective.lancedb.maintenance.manifest" in _MAINTENANCE_PACKAGE


@pytest.mark.parametrize(
    ("module", "path"),
    list(modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_forbidden_and_restricted_names(module: str, path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems = []
    strings = string_names(tree)
    for name, line in used_names(tree):
        if module in STRINGS_ALLOWED.get(name, set()) and (name, line) in strings:
            other = [
                node
                for node in ast.walk(tree)
                if getattr(node, "lineno", None) == line
                and (
                    (isinstance(node, ast.Attribute) and node.attr == name)
                    or (isinstance(node, ast.Name) and node.id == name)
                )
            ]
            if not other:
                continue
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


def called_names(tree: ast.AST) -> Iterator[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                yield func.id, node.lineno
            elif isinstance(func, ast.Attribute):
                yield func.attr, node.lineno


@pytest.mark.parametrize(
    ("module", "path"),
    list(modules()),
    ids=lambda v: v if isinstance(v, str) else v.name,
)
def test_restricted_calls(module: str, path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    problems = [
        f"{path.name}:{line}: {name}() is reserved for {CALL_RESTRICTED[name]}"
        for name, line in called_names(tree)
        if name in CALL_RESTRICTED
        and not any(
            module == prefix or module.startswith(prefix)
            for prefix in CALL_RESTRICTED[name]
        )
    ]
    assert not problems, "\n".join(problems)


def test_the_call_gate_sees_a_call() -> None:
    tree = ast.parse("x = Predicate(1)\ny = m.Predicate(2)\nz: Predicate")
    assert [name for name, _ in called_names(tree)] == ["Predicate", "Predicate"]


_RESTRICTED_MODULE = "collective.lancedb.security.restricted"


def test_show_inactive_is_used_by_one_function() -> None:
    path = SRC / "collective" / "lancedb" / "security" / "restricted.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    constants = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and node.value.value == "show_inactive"
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    users = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        and any(
            name == "show_inactive" or name in constants
            for name, _ in used_names(function)
        )
    }
    # requery passes it to keep the dates of a query the restricted catalog
    # already prepared, never to skip them.
    assert users == {"restricted_search", "requery"}


def test_the_gate_sees_a_name_in_a_string() -> None:
    tree = ast.parse('query = {"show_inactive": True}')
    assert ("show_inactive", 1) in list(used_names(tree))
