"""``explain_site_search`` is a public Python API (beta): its import path,
its signature and the fields of its result are held here and in the docs."""

from __future__ import annotations

import inspect
import re
from dataclasses import fields
from pathlib import Path

from collective.lancedb.search import explain
from collective.lancedb.search.explain import NotExplained
from collective.lancedb.search.explain import SearchExplanation
from collective.lancedb.search.explain import SearchExplanationResult
from collective.lancedb.search.explain import explain_site_search

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs" / "vector.md"
HEADING = "### Explaining a search (Python API)"
PATH = "collective.lancedb.search.explain.explain_site_search"

#: The fields a caller may rely on, in their order. A field may be added at
#: the end with a default; one is not removed or renamed before 1.0 without
#: a note in the change log.
RESULT_FIELDS = ("mode", "fallback_reason", "refused_reason", "items", "rerank")
ITEM_FIELDS = (
    "uid",
    "final_rank",
    "part",
    "keyword_rank",
    "rrf_keyword_rank",
    "keyword_score",
    "vector_rank",
    "vector_distance",
    "fused_score",
    "fused_rank",
)


def section() -> str:
    text = PAGE.read_text(encoding="utf-8")
    assert text.count(HEADING + "\n") == 1, HEADING
    body = text.split(HEADING + "\n", 1)[1]
    return re.split(r"^#{1,3} ", body, maxsplit=1, flags=re.MULTILINE)[0]


def table_names(text: str) -> list[str]:
    return re.findall(r"^\| `([^`]+)` \|", text, flags=re.MULTILINE)


def test_the_public_names_import() -> None:
    assert explain_site_search.__module__ == "collective.lancedb.search.explain"
    assert issubclass(NotExplained, ValueError)


def test_the_signature() -> None:
    parameters = inspect.signature(explain_site_search).parameters
    assert list(parameters) == ["site", "query", "rerank"]
    assert parameters["rerank"].default is True


def test_the_fields() -> None:
    assert tuple(f.name for f in fields(SearchExplanationResult)) == RESULT_FIELDS
    assert tuple(f.name for f in fields(SearchExplanation)) == ITEM_FIELDS


def test_the_docs_name_the_import_path() -> None:
    assert f"`{PATH}(" in section()


def test_the_docs_list_every_field_once() -> None:
    # One table for the result and one for each item, in the order above.
    names = table_names(section())
    assert names == list(RESULT_FIELDS) + list(ITEM_FIELDS)


def test_the_module_does_not_call_itself_internal() -> None:
    assert "internal" not in (explain.__doc__ or "").lower()
