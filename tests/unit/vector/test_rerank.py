"""The post-ranking hook of hybrid search, without a site: how its answer
is taken (``vector.rerank``), where the ranking applies it
(``rank_hybrid``, ``rank_candidates``) and how the hook is looked up and
run (``search.rerank``)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from typing import ClassVar

import pytest
from ZODB.POSException import ConflictError
from zope.component import getGlobalSiteManager
from zope.interface import Interface
from zope.interface import alsoProvides

from collective.lancedb.interfaces import IHybridReranker
from collective.lancedb.search import rerank as runner
from collective.lancedb.text.ast import Term
from collective.lancedb.vector import rerank as rerank_module
from collective.lancedb.vector.hybrid import fuse
from collective.lancedb.vector.rerank import APPLIED
from collective.lancedb.vector.rerank import DISABLED
from collective.lancedb.vector.rerank import ERROR
from collective.lancedb.vector.rerank import INVALID
from collective.lancedb.vector.rerank import NOT_REGISTERED
from collective.lancedb.vector.rerank import RerankAnswer
from collective.lancedb.vector.rerank import RerankCandidate
from collective.lancedb.vector.rerank import RerankQuery
from collective.lancedb.vector.rerank import checked_order
from collective.lancedb.vector.rerank import rerank_counts
from collective.lancedb.vector.service import DEPTH
from collective.lancedb.vector.service import Side
from collective.lancedb.vector.service import rank_hybrid

from .test_ranked_hits import DOCUMENTS
from .test_ranked_hits import World


@dataclass(frozen=True)
class Hit:
    """Stands in for an authorized hit."""

    uid: str
    brain: Any = None


def side(*uids: str) -> Side[Hit]:
    return Side(tuple(Hit(uid, f"brain-{uid}") for uid in uids), truncated=False)


def order(ranking: Any) -> list[str]:
    return [hit.uid for hit in ranking.hits]


KEYWORD = side(*(f"k{n:03d}" for n in range(DEPTH)))
VECTOR = side(*(f"v{n:03d}" for n in range(DEPTH)))


def answering(*uids: str) -> Any:
    """A reranker that puts ``uids`` first."""

    def rerank(fused: Any) -> RerankAnswer:
        return RerankAnswer(APPLIED, tuple(uids))

    return rerank


# -- test 3: without a hook nothing changes ------------------------------------


@pytest.mark.parametrize("cut", [True, False])
def test_without_a_hook_the_ranking_is_the_fused_one(cut: bool) -> None:
    fused = fuse(KEYWORD.hits, VECTOR.hits)
    kept = fused[:DEPTH] if cut else fused
    for ranking in (
        rank_hybrid(KEYWORD, VECTOR, cut=cut),
        rank_hybrid(KEYWORD, VECTOR, cut=cut, rerank=None),
    ):
        assert order(ranking) == [item.hit.uid for item in kept]
        assert dict(ranking.scores) == {item.hit.uid: item.score for item in kept}
        assert ranking.truncated is False
        assert ranking.rerank == NOT_REGISTERED


# -- the hook in rank_hybrid ---------------------------------------------------


def test_the_hook_is_given_every_fused_hit_before_the_cut() -> None:
    given: list[Any] = []

    def rerank(fused: Any) -> RerankAnswer:
        given.append(fused)
        return RerankAnswer(NOT_REGISTERED)

    rank_hybrid(KEYWORD, VECTOR, cut=True, rerank=rerank)
    (fused,) = given
    assert len(fused) == 2 * DEPTH
    assert [item.hit.uid for item in fused] == [
        item.hit.uid for item in fuse(KEYWORD.hits, VECTOR.hits)
    ]


def test_a_hit_below_the_cut_can_be_put_first() -> None:
    fused = fuse(KEYWORD.hits, VECTOR.hits)
    deep = fused[149].hit.uid
    ranking = rank_hybrid(KEYWORD, VECTOR, cut=True, rerank=answering(deep))
    assert order(ranking)[0] == deep
    assert len(ranking.hits) == DEPTH
    # The fused score and rank stay those of the fusion.
    assert ranking.scores[deep] == fused[149].score
    assert ranking.fused_ranks[deep] == 150
    assert ranking.rerank == APPLIED


def test_the_rest_follows_in_fused_order() -> None:
    fused = [item.hit.uid for item in fuse(KEYWORD.hits, VECTOR.hits)]
    ranking = rank_hybrid(
        KEYWORD, VECTOR, cut=False, rerank=answering(fused[3], fused[1])
    )
    assert order(ranking) == [
        fused[3],
        fused[1],
        *(uid for uid in fused if uid not in (fused[3], fused[1])),
    ]


def test_an_ignored_answer_keeps_the_fused_order() -> None:
    def rerank(fused: Any) -> RerankAnswer:
        return RerankAnswer(ERROR)

    ranking = rank_hybrid(KEYWORD, VECTOR, rerank=rerank)
    assert order(ranking) == order(rank_hybrid(KEYWORD, VECTOR))
    assert ranking.rerank == ERROR


# -- test 9 in rank_candidates: spans and details after the hook -----------------


def test_a_vector_only_hit_raised_from_below_the_cut_keeps_its_span_and_details() -> (
    None
):
    # The keyword side is scripted; the vector side finds the "alpha" ones.
    bodies = {f"k{n:03d}": f"omega {n} zeta" for n in range(110)}
    bodies.update({f"v{n:03d}": f"alpha {n}" for n in range(110)})
    world = World(bodies)
    world.backend.script_matches(DOCUMENTS, [f"k{n:03d}" for n in range(110)])
    whole = world.rank_with("hybrid", Term("alpha"), cut=False)
    keyword = {uid for uid, detail in whole.details.items() if detail.keyword_rank}
    deep = [
        (rank, hit.uid)
        for rank, hit in enumerate(whole.hits, start=1)
        if rank > DEPTH and hit.uid not in keyword
    ]
    assert deep, "no vector-only hit below the cut"
    rank, uid = deep[0]

    ranked = world.rank_with("hybrid", Term("alpha"), rerank=answering(uid))
    assert ranked.hits[0].uid == uid
    assert len(ranked.hits) == DEPTH
    assert ranked.rerank == APPLIED
    assert uid in ranked.spans
    detail = ranked.details[uid]
    assert detail.fused_rank == rank
    assert detail.fused_score == whole.details[uid].fused_score
    assert detail.vector_rank == whole.details[uid].vector_rank
    assert detail.keyword_rank is None
    # Every hit given has its details, the raised one included.
    assert set(ranked.details) == {hit.uid for hit in ranked.hits}


def test_vector_mode_does_not_call_the_hook() -> None:
    world = World({"a": "one", "b": "two"})
    called: list[Any] = []

    def rerank(fused: Any) -> RerankAnswer:
        called.append(fused)
        return RerankAnswer(APPLIED, ())

    ranked = world.rank_with("vector", "one", rerank=rerank)
    assert called == []
    assert ranked.rerank is None


# -- checked_order: what an answer may be --------------------------------------

UIDS = frozenset({"a", "b", "c"})


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (["b", "a"], ("b", "a")),
        (("c",), ("c",)),
        ([], ()),
        (iter(["a", "b", "c"]), ("a", "b", "c")),
        ((uid for uid in ["c", "b"]), ("c", "b")),
        ({"a": 1, "b": 2}, ("a", "b")),
    ],
)
def test_a_subset_in_any_iterable_is_taken(answer: Any, expected: Any) -> None:
    assert checked_order(answer, UIDS) == expected


@pytest.mark.parametrize(
    "answer",
    [
        ["a", "x"],
        ["a", "a"],
        ["a", 1],
        ["a", b"b"],
        "abc",
        b"abc",
        None,
        42,
    ],
)
def test_anything_else_is_invalid(answer: Any) -> None:
    assert checked_order(answer, UIDS) is None


def test_an_error_while_iterating_is_raised() -> None:
    def broken() -> Iterator[str]:
        yield "a"
        raise KeyError("x")

    with pytest.raises(KeyError):
        checked_order(broken(), UIDS)


# -- the runner: looking the hook up and running it ------------------------------


class Request:
    pass


class ILayer(Interface):
    pass


SITE = object()


@pytest.fixture
def request_() -> Iterator[Request]:
    request = Request()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runner, "getRequest", lambda: request)
        yield request


@pytest.fixture
def counts() -> Iterator[None]:
    rerank_module.clear_rerank_counts()
    yield
    rerank_module.clear_rerank_counts()


@pytest.fixture
def register() -> Iterator[Any]:
    registry = getGlobalSiteManager()
    registered: list[Any] = []

    def add(factory: Any, layer: Any = Interface) -> None:
        registry.registerAdapter(factory, (Interface, layer), IHybridReranker)
        registered.append((factory, layer))

    yield add
    for factory, layer in registered:
        registry.unregisterAdapter(factory, (Interface, layer), IHybridReranker)


class Recording:
    """A hook that records what it is given and answers ``answer``."""

    calls: ClassVar[list[tuple[RerankQuery, tuple[RerankCandidate, ...]]]] = []
    answer: Any = None

    def __init__(self, site: Any, request: Any) -> None:
        self.site = site
        self.request = request

    def rerank(self, query: RerankQuery, candidates: Any) -> Any:
        type(self).calls.append((query, candidates))
        answer = type(self).answer
        return answer(candidates) if callable(answer) else answer


@pytest.fixture
def recording(register: Any) -> Iterator[type[Recording]]:
    class Hook(Recording):
        calls: ClassVar[list[Any]] = []
        answer: Any = staticmethod(lambda candidates: [c.uid for c in candidates][::-1])

    register(Hook)
    yield Hook


FUSED = tuple(fuse(side("a", "b").hits, side("c", "a").hits))


def run(text: str = "the words", **kw: Any) -> RerankAnswer:
    return runner.reranker_for(SITE, text, **kw)(FUSED)


@pytest.mark.usefixtures("request_", "counts")
def test_the_hook_gets_the_text_and_the_fused_candidates(
    recording: type[Recording],
) -> None:
    answer = run('"open source" OR plone')
    ((query, candidates),) = recording.calls
    assert query == RerankQuery('"open source" OR plone')
    assert candidates == tuple(
        RerankCandidate(uid, f"brain-{uid}", rank, item.score, keyword, vector)
        for uid, rank, item, keyword, vector in (
            ("a", 1, FUSED[0], 1, 2),
            ("c", 2, FUSED[1], None, 1),
            ("b", 3, FUSED[2], 2, None),
        )
    )
    assert answer == RerankAnswer(APPLIED, ("b", "c", "a"))
    assert rerank_counts() == (1, {})


@pytest.mark.usefixtures("request_", "counts")
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (lambda candidates: ["b"], ("b",)),
        (lambda candidates: [], ()),
        (lambda candidates: (uid for uid in ["c", "a"]), ("c", "a")),
    ],
)
def test_a_partial_empty_or_generated_answer_is_applied(
    recording: type[Recording], answer: Any, expected: Any
) -> None:
    recording.answer = staticmethod(answer)
    assert run() == RerankAnswer(APPLIED, expected)
    assert rerank_counts() == (1, {})


def _raise(exc: Exception) -> Any:
    raise exc


def _broken_generator(candidates: Any) -> Iterator[str]:
    yield candidates[0].uid
    raise RuntimeError("down")


class NoMethod:
    def __init__(self, site: Any, request: Any) -> None:
        pass


class NotCallable(NoMethod):
    rerank = "not a method"


class FactoryFails:
    def __init__(self, site: Any, request: Any) -> None:
        raise OSError("no service")


@pytest.mark.usefixtures("request_", "counts")
@pytest.mark.parametrize(
    "breaking",
    ["raises", "factory", "no_method", "not_callable", "generator"],
)
def test_a_failing_hook_is_an_error(
    register: Any, breaking: str, caplog: pytest.LogCaptureFixture
) -> None:
    if breaking == "factory":
        register(FactoryFails)
    elif breaking == "no_method":
        register(NoMethod)
    elif breaking == "not_callable":
        register(NotCallable)
    else:

        class Hook(Recording):
            calls: ClassVar[list[Any]] = []
            answer = staticmethod(
                _broken_generator
                if breaking == "generator"
                else lambda candidates: _raise(ValueError("secret text"))
            )

        register(Hook)
    assert run() == RerankAnswer(ERROR)
    assert rerank_counts() == (0, {ERROR: 1})
    (record,) = [r for r in caplog.records if "rerank" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert record.getMessage().startswith("hybrid rerank ignored (error; ")
    # The type only: a message may carry text or paths.
    assert "secret" not in record.getMessage()


@pytest.mark.usefixtures("request_", "counts")
@pytest.mark.parametrize(
    "answer",
    [["a", "x"], ["a", "a"], ["a", 1], "abc", b"ab", None, 42],
)
def test_an_invalid_answer_is_ignored_as_a_whole(
    recording: type[Recording], answer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    recording.answer = answer
    assert run() == RerankAnswer(INVALID)
    assert rerank_counts() == (0, {INVALID: 1})
    assert any(
        r.getMessage().startswith("hybrid rerank ignored (invalid; ")
        for r in caplog.records
    )


@pytest.mark.usefixtures("request_", "counts")
@pytest.mark.parametrize("where", ["rerank", "factory", "generator"])
def test_a_conflict_is_raised(register: Any, where: str) -> None:
    def conflict(*args: Any) -> Any:
        raise ConflictError()

    if where == "factory":
        register(conflict)
    else:

        def generator(candidates: Any) -> Iterator[str]:
            yield "a"
            raise ConflictError()

        class Hook(Recording):
            calls: ClassVar[list[Any]] = []
            answer = staticmethod(generator if where == "generator" else conflict)

        register(Hook)
    with pytest.raises(ConflictError):
        run()
    assert rerank_counts() == (0, {})
    # The mark is down again: the next search runs its hook.
    assert not runner.running()


@pytest.mark.usefixtures("counts")
def test_no_request_means_no_hook(
    recording: type[Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "getRequest", lambda: None)
    assert run() == RerankAnswer(NOT_REGISTERED)
    assert recording.calls == []
    assert rerank_counts() == (0, {})


@pytest.mark.usefixtures("counts")
def test_a_hook_of_a_layer_needs_the_layer(register: Any, request_: Request) -> None:
    class Hook(Recording):
        calls: ClassVar[list[Any]] = []
        answer = staticmethod(lambda candidates: [])

    register(Hook, ILayer)
    assert run() == RerankAnswer(NOT_REGISTERED)
    assert Hook.calls == []
    alsoProvides(request_, ILayer)
    assert run() == RerankAnswer(APPLIED, ())
    assert len(Hook.calls) == 1


@pytest.mark.usefixtures("request_", "counts")
def test_no_hook_counts_nothing() -> None:
    assert run() == RerankAnswer(NOT_REGISTERED)
    assert rerank_counts() == (0, {})


@pytest.mark.usefixtures("request_", "counts")
def test_disabled_does_not_look_up(recording: type[Recording]) -> None:
    assert run(enabled=False) == RerankAnswer(DISABLED)
    assert recording.calls == []
    assert rerank_counts() == (0, {})


# -- 24: the fused score ------------------------------------------------------------


@pytest.mark.usefixtures("request_", "counts")
@pytest.mark.parametrize("cut", [True, False])
def test_each_candidate_carries_the_fused_score_of_the_ranking(
    recording: type[Recording], cut: bool
) -> None:
    # The hook reverses the order: the scores stay those of the fusion.
    ranking = rank_hybrid(
        KEYWORD, VECTOR, cut=cut, rerank=runner.reranker_for(SITE, "words")
    )
    ((_, candidates),) = recording.calls
    assert ranking.rerank == APPLIED
    kept = [c for c in candidates if c.uid in ranking.scores]
    assert len(kept) == len(ranking.hits)
    for candidate in kept:
        assert type(candidate.fused_score) is float
        # Bit for bit, not only equal.
        assert candidate.fused_score.hex() == ranking.scores[candidate.uid].hex()
