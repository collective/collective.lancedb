"""explain_site_search: the ranks and scores behind the search page's
answer, for the documents the user was given only."""

from __future__ import annotations

from typing import Any

import pytest
from plone.app.testing import logout

from collective.lancedb import reasons
from collective.lancedb.catalog import index as index_module
from collective.lancedb.restapi.search import ACCEPTED
from collective.lancedb.search import explain as explain_module
from collective.lancedb.search.explain import NotExplained
from collective.lancedb.search.explain import SearchExplanationResult
from collective.lancedb.search.explain import explain_site_search
from collective.lancedb.vector.hybrid import RRF_K

from .conftest import Lance
from .hybrid_world import MARKED
from .hybrid_world import World

pytestmark = [pytest.mark.plone, pytest.mark.usefixtures("hybrid_login")]


def explain(world: World, text: Any = MARKED, **query: Any) -> SearchExplanationResult:
    return explain_site_search(world.portal, {"SearchableText": text, **query})


def by_name(world: World, result: SearchExplanationResult) -> dict[str, Any]:
    names = {uid: name for name, uid in world.uids.items()}
    return {names[item.uid]: item for item in result.items}


def test_hybrid_answer_is_explained_in_its_order(world: World) -> None:
    result = explain(world)
    assert result.mode == "hybrid"
    assert (result.fallback_reason, result.refused_reason) == (None, None)
    items = by_name(world, result)
    assert list(items) == world.search() == ["mid", "kw", "near", "far"]
    assert [item.final_rank for item in result.items] == [1, 2, 3, 4]
    assert {item.part for item in result.items} == {"fused"}
    assert (items["kw"].keyword_rank, items["mid"].keyword_rank) == (1, 2)
    assert (items["kw"].rrf_keyword_rank, items["mid"].rrf_keyword_rank) == (1, 2)
    assert items["near"].keyword_rank is None
    assert [items[n].vector_rank for n in ("near", "mid", "far", "kw")] == [1, 2, 3, 4]
    assert items["near"].vector_distance < items["far"].vector_distance
    assert items["mid"].fused_score == pytest.approx(2 / (RRF_K + 2))
    assert items["near"].fused_score == pytest.approx(1 / (RRF_K + 1))


def test_full_text_is_read_once(world: World) -> None:
    world.lance.entrance.backend.match_calls.clear()
    explain(world)
    assert len(world.lance.entrance.backend.match_calls) == 1


def test_fallback_keeps_the_keyword_values_and_its_reason(world: World) -> None:
    world.vector.setting("vector_enabled", False)
    result = explain(world)
    assert result.mode == "keyword"
    assert result.fallback_reason == reasons.VECTOR_DISABLED
    assert result.refused_reason is None
    items = by_name(world, result)
    assert list(items) == ["kw", "mid"]
    assert [item.keyword_rank for item in result.items] == [1, 2]
    assert {item.part for item in result.items} == {"keyword"}
    assert all(item.vector_rank is None for item in result.items)
    assert all(item.fused_score is None for item in result.items)


def test_fallback_with_no_result_keeps_its_reason(world: World) -> None:
    world.vector.setting("vector_enabled", False)
    world.match()
    result = explain(world)
    assert result.items == ()
    assert result.fallback_reason == reasons.VECTOR_DISABLED


def test_refused_search_has_its_reason_and_no_items(world: World) -> None:
    world.lance.entrance.backend.script_matches(
        world.vector.documents, [], reason=reasons.LANCE_TIMEOUT
    )
    result = explain(world)
    assert result.items == ()
    assert result.refused_reason == reasons.LANCE_TIMEOUT
    assert result.fallback_reason is None


def test_hidden_matches_shift_no_rank(world: World) -> None:
    world.add({"hidden": "apples"}, publish=False)
    world.embed()
    # The words find the hidden document first; the user is anonymous.
    world.match("hidden", "kw", "mid")
    logout()
    result = explain(world)
    items = by_name(world, result)
    assert "hidden" not in items
    assert (items["kw"].keyword_rank, items["mid"].keyword_rank) == (1, 2)
    assert [item.final_rank for item in result.items] == list(
        range(1, len(result.items) + 1)
    )


def test_keyword_rank_is_the_full_text_order_under_another_sort(world: World) -> None:
    result = explain(world, "search", sort_on="sortable_title", sort_order="reverse")
    items = by_name(world, result)
    # The answer in reverse title order, the ranks of the full text.
    assert list(items) == ["mid", "kw"]
    assert (items["kw"].keyword_rank, items["mid"].keyword_rank) == (1, 2)
    assert result.mode == "keyword"


def test_page_and_limit_are_left_out(world: World) -> None:
    result = explain(world, b_start=1, b_size=1, sort_limit=1)
    assert len(result.items) == 4


def test_nothing_is_kept_after_the_call(world: World) -> None:
    explain(world)
    assert explain_module._collecting.get() is None
    # An ordinary search afterwards is as before and collects nothing.
    assert world.search() == ["mid", "kw", "near", "far"]
    assert explain_module._collecting.get() is None


def test_error_is_raised_and_leaves_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("the catalog failed")

    monkeypatch.setattr(world.catalog, "searchResults", broken)
    with pytest.raises(RuntimeError):
        explain(world)
    assert explain_module._collecting.get() is None


def test_distance_is_the_current_chunks(world: World) -> None:
    # "far" also has a chunk of an older body, equal to the query: it is
    # never the distance given.
    uid = world.uids["far"]
    backend = world.lance.entrance.backend
    state = backend._table(world.vector.chunks)
    (row,) = [row for row in state.rows if row["uid"] == uid]
    stale = dict(row)
    stale["chunk_index"] = 1
    stale["vector"] = world.vector.search_model.embed_passages(["search"])[0]
    stale["body_version"] = row["body_version"] + 1
    backend._add_raw_row(world.vector.chunks, stale)
    items = by_name(world, explain(world))
    assert items["far"].vector_distance > 0.1


def test_rest_service_does_not_take_explain() -> None:
    assert "explain" not in ACCEPTED


def test_results_without_the_full_text_index_are_not_explained(world: World) -> None:
    # Conditions only: the full-text index is not asked, nothing tells of
    # the current bodies.
    with pytest.raises(NotExplained):
        explain_site_search(world.portal, {"portal_type": "Document"})
    assert explain_module._collecting.get() is None


def test_answer_of_another_index_is_not_explained(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stands for an index that does not tell what it answered.
    monkeypatch.setattr(index_module, "collector_for", lambda site: None)
    with pytest.raises(NotExplained):
        explain(world)
    assert explain_module._collecting.get() is None


def test_an_empty_answer_without_the_index_is_empty(world: World) -> None:
    result = explain_site_search(world.portal, {"portal_type": "No such type"})
    assert (result.items, result.fallback_reason, result.refused_reason) == (
        (),
        None,
        None,
    )


def test_scores_are_kept_for_an_explanation_only(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = world.lance.entrance.backend
    asked: list[bool] = []
    real = backend.match_uids

    def spy(*args: Any, **kw: Any) -> Any:
        asked.append(kw.get("with_scores", False))
        return real(*args, **kw)

    monkeypatch.setattr(backend, "match_uids", spy)
    world.search()
    explain(world)
    assert asked == [False, True]


@pytest.mark.slow
def test_matches_after_the_fusion_and_outside_its_keyword_side(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector.service import DEPTH

    world = World(lance, monkeypatch)
    # One more keyword match than the fusion takes, then one the meaning
    # finds too.
    words = {f"k{number:03d}": "apples" for number in range(DEPTH + 1)}
    world.add(words)
    world.add({"both": "search search"})
    world.embed()
    world.vector.backend.delete_chunks(
        world.vector.chunks, [world.uids[n] for n in words]
    )
    world.match(*words, "both")
    items = by_name(world, explain(world))
    last = f"k{DEPTH:03d}"
    assert items[last].part == "keyword_rest"
    assert items[last].keyword_rank == DEPTH + 1
    assert (items[last].rrf_keyword_rank, items[last].fused_score) == (None, None)
    assert items["both"].part == "fused"
    assert items["both"].keyword_rank == DEPTH + 2
    assert items["both"].rrf_keyword_rank is None
    assert items["both"].vector_rank == 1
    assert items["both"].fused_score == pytest.approx(1 / (RRF_K + 1))
    assert [item.final_rank for item in explain(world).items] == list(
        range(1, DEPTH + 3)
    )
