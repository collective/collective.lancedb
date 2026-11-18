"""The search service's branch for mode=vector and mode=hybrid (spec 09
8.1): the ranking comes from vector.service.ranked_hits, stubbed here; the
service checks the request, opens the gate, pages the ranked hits and
makes the snippets."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles

from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.search.service import DISPLAY_UNAVAILABLE
from collective.lancedb.search.service import NOT_REQUESTED
from collective.lancedb.search.service import InvalidRequest
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.search.service import SearchService
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.security.authorizer import AuthorizedHit
from collective.lancedb.vector import service as vector_service
from collective.lancedb.vector.service import RankedHits

from ..entries.conftest import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

NAMES = ("pub0", "pub1", "pub2", "pub3", "pub4")


@pytest.fixture
def anonymous(site: Site) -> Iterator[Site]:
    logout()
    yield site
    setRoles(site.portal, TEST_USER_ID, ["Manager"])
    login(site.portal, TEST_USER_NAME)


class Ranking:
    """Stands for ranked_hits: records its calls, answers ``ranked``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.ranked: RankedHits | None = None
        self.refusal: str | None = None

    def __call__(
        self, handle: Any, catalog: Any, request: Any, parsed: Any, tokens: Any
    ) -> RankedHits:
        self.calls.append(
            {"handle": handle, "request": request, "parsed": parsed, "tokens": tokens}
        )
        if self.refusal is not None:
            raise SearchUnavailable(self.refusal)
        assert self.ranked is not None
        return self.ranked


@pytest.fixture
def ranking(anonymous: Site, monkeypatch: pytest.MonkeyPatch) -> Ranking:
    found = Ranking()
    monkeypatch.setattr(vector_service, "ranked_hits", found)
    found.ranked = ranked(anonymous, NAMES)
    return found


def ranked(
    site: Site,
    names: tuple[str, ...],
    *,
    spans: dict[str, tuple[int, int]] | None = None,
    truncated: bool = False,
) -> RankedHits:
    catalog = site.portal.portal_catalog
    hits = []
    for name in names:
        (brain,) = catalog(UID=site.uids[name])
        hits.append(AuthorizedHit(site.uids[name], brain))
    return RankedHits(
        hits=tuple(hits),
        spans={site.uids[name]: span for name, span in (spans or {}).items()},
        truncated=truncated,
    )


def search(site: Site, mode: str = "vector", **kw: Any) -> Any:
    return SearchService(site.portal).search(
        SearchRequest(text=kw.pop("text", "kumquat"), mode=mode, **kw)
    )


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_page_of_the_ranked_hits(anonymous: Site, ranking: Ranking, mode: str) -> None:
    found = search(anonymous, mode, offset=1, limit=2, include_snippet=False)
    assert [item.hit.uid for item in found.items] == [
        anonymous.uids["pub1"],
        anonymous.uids["pub2"],
    ]
    assert found.has_more is True
    # Only the best results are ranked: no total.
    assert found.total is None
    assert found.truncated is False
    assert found.mode == mode
    assert [item.snippet_unavailable for item in found.items] == [NOT_REQUESTED] * 2


def test_page_ending_on_the_last_hit_has_no_more(
    anonymous: Site, ranking: Ranking
) -> None:
    found = search(anonymous, offset=3, limit=2, include_snippet=False)
    assert len(found.items) == 2
    assert found.has_more is False


def test_last_page_has_no_more_and_keeps_truncated(
    anonymous: Site, ranking: Ranking
) -> None:
    ranking.ranked = ranked(anonymous, NAMES, truncated=True)
    found = search(anonymous, offset=3, limit=5, include_snippet=False)
    assert len(found.items) == 2
    assert found.has_more is False
    assert found.truncated is True


@pytest.mark.parametrize(
    ("offset", "limit", "accepted"), [(0, 100, True), (99, 1, True), (90, 11, False)]
)
def test_depth_is_100_at_most(
    anonymous: Site, ranking: Ranking, offset: int, limit: int, accepted: bool
) -> None:
    if accepted:
        search(anonymous, offset=offset, limit=limit, include_snippet=False)
    else:
        with pytest.raises(InvalidRequest, match="100"):
            search(anonymous, offset=offset, limit=limit)
        assert ranking.calls == []


def test_ranking_gets_the_users_tokens_and_checked_filters(
    anonymous: Site, ranking: Ranking
) -> None:
    search(
        anonymous,
        "hybrid",
        filters={"portal_type": ("Document",)},
        include_snippet=False,
    )
    (call,) = ranking.calls
    assert call["tokens"] == Tokens(("Anonymous",))
    assert call["request"].mode == "hybrid"
    # The checked copy (a list), not the caller's value.
    assert dict(call["request"].filters) == {"portal_type": ["Document"]}
    assert call["parsed"].node is not None
    assert call["handle"].table == anonymous.table


def test_bad_filter_is_refused_before_ranking(
    anonymous: Site, ranking: Ranking
) -> None:
    with pytest.raises(InvalidRequest):
        search(anonymous, filters={"sort_on": "id"})
    assert ranking.calls == []


def test_gate_refusal_comes_before_ranking(anonymous: Site, ranking: Ranking) -> None:
    anonymous.marker("not_built")
    with pytest.raises(SearchUnavailable) as raised:
        search(anonymous)
    assert raised.value.reason == "not_built"
    assert ranking.calls == []


def test_ranking_refusal_is_not_answered_by_keywords(
    anonymous: Site, ranking: Ranking
) -> None:
    ranking.refusal = "chunks_not_built"
    with pytest.raises(SearchUnavailable) as raised:
        search(anonymous, "hybrid")
    assert raised.value.reason == "chunks_not_built"


def test_keyword_mode_never_ranks(anonymous: Site, ranking: Ranking) -> None:
    anonymous.match("pub2")
    search(anonymous, "keyword")
    assert ranking.calls == []


def test_snippets_by_span_or_by_words(anonymous: Site, ranking: Ranking) -> None:
    anonymous.settle()
    # pub0 and pub1 were found by the vector side only, pub2 by the words.
    ranking.ranked = ranked(
        anonymous,
        ("pub0", "pub1", "pub2"),
        spans={"pub0": (0, 4), "pub1": (3, 50)},
    )
    found = search(anonymous, "hybrid", limit=3)
    by_span, out_of_body, by_words = found.items
    assert by_span.snippet is not None
    assert by_span.snippet.text.startswith("kumq")
    assert by_span.snippet.highlights == ()
    # The span no longer fits the body: nothing is shown in part.
    assert out_of_body.snippet is None
    assert out_of_body.snippet_unavailable == DISPLAY_UNAVAILABLE
    assert by_words.snippet is not None
    assert by_words.snippet.highlights != ()


def test_unsettled_text_is_not_shown_by_span(
    anonymous: Site, ranking: Ranking, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.search import service

    anonymous.settle()
    unsettled = frozenset({anonymous.uids["pub0"]})
    monkeypatch.setattr(service, "display_unsafe_uids", lambda site, uids: unsettled)
    ranking.ranked = ranked(anonymous, ("pub0",), spans={"pub0": (0, 4)})
    (item,) = search(anonymous, limit=1).items
    assert item.snippet is None
    assert item.snippet_unavailable == DISPLAY_UNAVAILABLE
