"""The counts of the search page's hybrid ranking: what the full-text index
did, by reason, in this process."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from collective.lancedb import reasons
from collective.lancedb import site as site_module
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.shared import use_backend
from collective.lancedb.maintenance.status import collect_status
from collective.lancedb.search.explain import explain_site_search
from collective.lancedb.security import restricted
from collective.lancedb.vector import service as service_module
from collective.lancedb.vector.service import site_search_counts

from .hybrid_world import MARKED
from .hybrid_world import World

pytestmark = [
    pytest.mark.plone,
    pytest.mark.usefixtures("hybrid_login", "site_search_counts"),
]


def test_a_hybrid_ranking_is_counted(world: World) -> None:
    world.search()
    world.search()
    assert site_search_counts() == (2, {})


@pytest.mark.parametrize(
    ("breaking", "reason"),
    [
        ("disabled", reasons.VECTOR_DISABLED),
        ("negation", reasons.UNSUPPORTED_SYNTAX),
        ("not_installed", reasons.VECTOR_NOT_INSTALLED),
    ],
)
def test_a_fallback_is_counted_by_its_reason(
    world: World, breaking: str, reason: str
) -> None:
    text = "search"
    if breaking == "disabled":
        world.vector.setting("vector_enabled", False)
    elif breaking == "negation":
        text = "search -apples"
    else:
        # Without the extra, a site set to hybrid still asks for it.
        world.vector.installed = False
    world.search(text)
    assert site_search_counts() == (0, {reason: 1})


def test_a_query_longer_than_the_model_takes_is_ranked(world: World) -> None:
    # The model embeds the beginning: the page keeps the hybrid ranking.
    text = "search " + " ".join(f"w{number}" for number in range(600))
    found = world.search(text)
    assert site_search_counts() == (1, {})
    assert "near" in found


def test_a_keyword_site_counts_nothing(world: World) -> None:
    world.vector.setting("site_search_mode", "keyword")
    world.search()
    world.ordered("search")
    assert site_search_counts() == (0, {})


def test_the_explanation_api_counts_too(world: World) -> None:
    explain_site_search(world.portal, {"SearchableText": MARKED})
    assert site_search_counts() == (1, {})


def test_a_failed_authorization_is_counted_as_a_lance_error(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("the catalog failed")

    monkeypatch.setattr(restricted, "requery", broken)
    assert world.search() == ["kw", "mid"]
    assert site_search_counts() == (0, {reasons.LANCE_ERROR: 1})


#: Put in the message of the read errors below: never logged.
MARK = "MARK-5c1e /plone/secret"


@pytest.mark.parametrize("where", ["vector_side", "chunks_refresh"])
def test_a_read_error_of_lance_is_answered_by_keywords_and_counted(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    where: str,
) -> None:
    keyword = world.ordered("search")

    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendReadError(MARK)

    if where == "vector_side":
        # LanceDB fails while it reads the chunks for the vector side.
        monkeypatch.setattr(world.lance.entrance.backend, "search_vector", broken)
    else:
        monkeypatch.setattr(site_module, "refresh_extra_table", broken)
    with caplog.at_level(logging.WARNING, logger=service_module.__name__):
        found = world.search()
    assert found == keyword == ["kw", "mid"]
    # A whole keyword answer: nothing is declared, no notice is shown.
    assert world.lance.declared == []
    assert site_search_counts() == (0, {reasons.LANCE_ERROR: 1})
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == service_module.__name__
    ]
    assert warnings == [f"site search answered by keywords ({reasons.LANCE_ERROR})"]
    assert "MARK-5c1e" not in caplog.text
    # The status page shows the count of this process (reading the fake
    # backend: the process's shared one is never opened here).
    with use_backend(world.lance.entrance.backend):
        shown = collect_status(world.portal).values["vector"]
    assert shown["site_search_fallbacks"] == {reasons.LANCE_ERROR: 1}
