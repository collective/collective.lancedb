"""The post-ranking hook on the site's search page: a real catalog and real
users, a fake backend and a fake model (see ``hybrid_world``)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any
from typing import ClassVar

import pytest
from plone.app.testing import logout
from ZODB.POSException import ConflictError
from zope.component import getGlobalSiteManager
from zope.interface import Interface
from zope.interface import alsoProvides

from collective.lancedb.backend.shared import use_backend
from collective.lancedb.interfaces import ICollectiveLancedbLayer
from collective.lancedb.interfaces import IHybridReranker
from collective.lancedb.interfaces import RerankCandidate
from collective.lancedb.interfaces import RerankQuery
from collective.lancedb.maintenance.status import collect_status
from collective.lancedb.search import rerank as runner
from collective.lancedb.search.explain import explain_site_search
from collective.lancedb.text.syntax import parse_catalog_text
from collective.lancedb.vector import rerank as rerank_module
from collective.lancedb.vector.rerank import rerank_counts
from collective.lancedb.vector.service import site_search_counts
from collective.lancedb.vector.service import vector_text

from .hybrid_world import MARKED
from .hybrid_world import World

pytestmark = [
    pytest.mark.plone,
    pytest.mark.usefixtures("hybrid_login", "site_search_counts", "counts"),
]

#: The fused order of the world (see test_site_hybrid).
FUSED = ["mid", "kw", "near", "far"]


@pytest.fixture
def counts() -> Iterator[None]:
    rerank_module.clear_rerank_counts()
    yield
    rerank_module.clear_rerank_counts()


class Hook:
    """Records each call; answers with ``answer(world, candidates)``."""

    calls: list[tuple[RerankQuery, tuple[RerankCandidate, ...]]]
    made: int
    answer: Any
    world: World

    def __init__(self, site: Any, request: Any) -> None:
        cls = type(self)
        cls.made += 1
        if cls.on_make is not None:
            cls.on_make(cls.world)

    on_make: Any = None

    def rerank(self, query: RerankQuery, candidates: Any) -> Any:
        cls = type(self)
        cls.calls.append((query, candidates))
        return cls.answer(cls.world, candidates)


@pytest.fixture
def hook(world: World) -> Iterator[type[Hook]]:
    class Registered(Hook):
        calls: ClassVar[list[Any]] = []
        made = 0
        answer = staticmethod(
            lambda world, candidates: [c.uid for c in candidates][::-1]
        )

    Registered.world = world
    registry = getGlobalSiteManager()
    registry.registerAdapter(Registered, (Interface, Interface), IHybridReranker)
    yield Registered
    registry.unregisterAdapter(Registered, (Interface, Interface), IHybridReranker)


def names(world: World, candidates: Any) -> list[str]:
    by_uid = {uid: name for name, uid in world.uids.items()}
    return [by_uid[c.uid] for c in candidates]


# -- 9, 10: the hook orders the page ---------------------------------------------


def test_the_hook_orders_the_search_page(world: World, hook: type[Hook]) -> None:
    assert world.search() == FUSED[::-1]
    ((_, candidates),) = hook.calls
    assert names(world, candidates) == FUSED
    assert [c.fused_rank for c in candidates] == [1, 2, 3, 4]
    assert all(c.uid == c.brain.UID for c in candidates)
    assert rerank_counts() == (1, {})
    # The hybrid ranking itself is counted as before.
    assert site_search_counts() == (1, {})


def test_a_partial_answer_is_followed_by_the_fused_order(
    world: World, hook: type[Hook]
) -> None:
    hook.answer = staticmethod(lambda world, candidates: [world.uids["far"]])
    assert world.search() == ["far", "mid", "kw", "near"]


def test_keyword_matches_outside_the_fusion_still_follow(
    world: World, hook: type[Hook]
) -> None:
    # A keyword match the fusion does not hold keeps its place after it.
    hook.answer = staticmethod(lambda world, candidates: [])
    assert world.search() == FUSED
    assert rerank_counts() == (1, {})


# -- 11, 12: failures ----------------------------------------------------------


def test_a_failing_hook_leaves_the_fused_order(world: World, hook: type[Hook]) -> None:
    def broken(world: World, candidates: Any) -> Any:
        raise OSError("down")

    hook.answer = staticmethod(broken)
    assert world.search() == FUSED
    assert rerank_counts() == (0, {"error": 1})


def test_an_invalid_answer_leaves_the_fused_order(
    world: World, hook: type[Hook]
) -> None:
    hook.answer = staticmethod(lambda world, candidates: ["not-a-candidate"])
    assert world.search() == FUSED
    assert rerank_counts() == (0, {"invalid": 1})


def test_a_conflict_in_the_hook_is_raised(world: World, hook: type[Hook]) -> None:
    def conflict(world: World, candidates: Any) -> Any:
        raise ConflictError()

    hook.answer = staticmethod(conflict)
    with pytest.raises(ConflictError):
        world.search()
    hook.answer = staticmethod(lambda world, candidates: [])
    assert world.search() == FUSED


# -- 14: only what the user may find -------------------------------------------


def test_the_hook_is_given_authorized_hits_only(world: World, hook: type[Hook]) -> None:
    world.add({"secret": "search search search"}, publish=False)
    world.embed()
    logout()
    world.search()
    ((_, candidates),) = hook.calls
    assert "secret" not in names(world, candidates)
    assert set(names(world, candidates)) == set(FUSED)


# -- 15, 16: no request, another layer -------------------------------------------


def test_without_a_request_no_hook_is_looked_up(
    world: World, hook: type[Hook], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "getRequest", lambda: None)
    assert world.search() == FUSED
    assert (hook.made, hook.calls) == (0, [])
    assert rerank_counts() == (0, {})
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    assert result.rerank == "not_registered"


class IOtherLayer(Interface):
    pass


def test_a_hook_of_a_layer_runs_with_that_layer_only(world: World) -> None:
    class Layered(Hook):
        calls: ClassVar[list[Any]] = []
        made = 0
        answer = staticmethod(lambda world, candidates: [])

    Layered.world = world
    registry = getGlobalSiteManager()
    registry.registerAdapter(Layered, (Interface, IOtherLayer), IHybridReranker)
    try:
        world.search()
        assert Layered.calls == []
        alsoProvides(world.portal.REQUEST, IOtherLayer)
        world.search()
        assert len(Layered.calls) == 1
    finally:
        registry.unregisterAdapter(Layered, (Interface, IOtherLayer), IHybridReranker)


# -- 17: no hook within the hook ---------------------------------------------------


@pytest.mark.parametrize("where", ["rerank", "factory", "generator"])
def test_a_search_within_the_hook_is_answered_without_it(
    world: World, hook: type[Hook], where: str
) -> None:
    inner: list[list[str]] = []

    def search(world: World) -> None:
        inner.append(world.search())

    if where == "factory":
        hook.on_make = staticmethod(search)
    elif where == "rerank":

        def answer(world: World, candidates: Any) -> Any:
            search(world)
            return [c.uid for c in candidates][::-1]

        hook.answer = staticmethod(answer)
    else:

        def answer(world: World, candidates: Any) -> Any:
            uids = [c.uid for c in candidates][::-1]
            for position, uid in enumerate(uids):
                if position == 1:
                    search(world)
                yield uid

        hook.answer = staticmethod(answer)

    assert world.search() == FUSED[::-1]
    # Inside: the fused order, the hook neither made nor called again.
    assert inner == [FUSED]
    assert (hook.made, len(hook.calls)) == (1, 1)
    assert rerank_counts() == (1, {})
    # Two rankings were made, the inner one included.
    assert site_search_counts() == (2, {})


@pytest.mark.parametrize("ending", ["error", "conflict"])
def test_the_mark_is_down_after_a_failure(
    world: World, hook: type[Hook], ending: str
) -> None:
    def broken(world: World, candidates: Any) -> Any:
        raise ConflictError() if ending == "conflict" else OSError("down")

    hook.answer = staticmethod(broken)
    with contextlib.suppress(ConflictError):
        world.search()
    assert not runner.running()
    hook.answer = staticmethod(
        lambda world, candidates: [c.uid for c in candidates][::-1]
    )
    hook.calls.clear()
    assert world.search() == FUSED[::-1]
    assert len(hook.calls) == 1


def test_a_search_within_the_hook_stops_an_explanation(
    world: World, hook: type[Hook]
) -> None:
    # One call explains one search: the hook's own search would be a
    # second answer of the index, so the explanation stops as before.
    def answer(world: World, candidates: Any) -> Any:
        world.search()
        return []

    hook.answer = staticmethod(answer)
    with pytest.raises(RuntimeError, match="answered twice"):
        explain_site_search(world.portal, {"SearchableText": MARKED})
    assert not runner.running()


# -- 18: explain -------------------------------------------------------------------


def test_explain_tells_the_hook_and_the_fused_ranks(
    world: World, hook: type[Hook]
) -> None:
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    assert result.rerank == "applied"
    by_uid = {uid: name for name, uid in world.uids.items()}
    assert [by_uid[item.uid] for item in result.items] == FUSED[::-1]
    assert [item.final_rank for item in result.items] == [1, 2, 3, 4]
    assert [item.fused_rank for item in result.items] == [4, 3, 2, 1]
    # The fused score stays that of the fusion: not in the answer's order.
    scores = [item.fused_score for item in result.items]
    assert scores == sorted(scores)


def test_the_hook_is_given_the_fused_scores_of_explain(
    world: World, hook: type[Hook]
) -> None:
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    ((_, candidates),) = hook.calls
    explained = {item.uid: item.fused_score for item in result.items}
    assert {c.uid: c.fused_score for c in candidates} == explained
    assert all(type(score) is float for score in explained.values())


def test_explain_without_the_hook(world: World, hook: type[Hook]) -> None:
    result = explain_site_search(world.portal, {"SearchableText": MARKED}, rerank=False)
    assert result.rerank == "disabled"
    assert hook.calls == []
    by_uid = {uid: name for name, uid in world.uids.items()}
    assert [by_uid[item.uid] for item in result.items] == FUSED
    assert [item.fused_rank for item in result.items] == [1, 2, 3, 4]
    assert rerank_counts() == (0, {})


def test_explain_of_a_failing_hook(world: World, hook: type[Hook]) -> None:
    hook.answer = staticmethod(lambda world, candidates: None)
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    assert result.rerank == "invalid"


def test_explain_without_a_hook_registered(world: World) -> None:
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    assert result.rerank == "not_registered"


def test_explain_of_a_keyword_answer_has_no_hook(world: World) -> None:
    world.vector.setting("vector_enabled", False)
    result = explain_site_search(world.portal, {"SearchableText": MARKED})
    assert result.rerank is None
    assert all(item.fused_rank is None for item in result.items)


# -- 19: the status page -------------------------------------------------------------


def test_the_status_page_shows_the_counts(world: World, hook: type[Hook]) -> None:
    world.search()
    hook.answer = staticmethod(lambda world, candidates: 42)
    world.search()
    with use_backend(world.lance.entrance.backend):
        shown = collect_status(world.portal).values["vector"]
    assert shown["rerank_applied"] == 1
    assert shown["rerank_ignored"] == {"invalid": 1}


# -- 23: the text the hook is given ---------------------------------------------------


def test_the_search_page_gives_the_munged_words(world: World, hook: type[Hook]) -> None:
    request = world.portal.REQUEST
    alsoProvides(request, ICollectiveLancedbLayer)
    raw = '"search results" OR plums'
    request.form.clear()
    request.form.update({"SearchableText": raw})
    view = world.portal.restrictedTraverse("@@search")
    munged = view.filter_query({})["SearchableText"]["query"]
    list(view.results(batch=False))
    ((query, _),) = hook.calls
    assert query == RerankQuery(munged)
    node = parse_catalog_text(munged).node
    assert query.text != vector_text(node)
    assert query.text != raw
