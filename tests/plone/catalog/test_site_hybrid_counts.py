"""The counts of the search page's hybrid ranking: what the full-text index
did, by reason, in this process."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb import reasons
from collective.lancedb.search.explain import explain_site_search
from collective.lancedb.security import restricted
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
