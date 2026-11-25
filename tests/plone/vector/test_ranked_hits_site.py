"""ranked_hits on a real site: its settings, its catalog, its users."""

from __future__ import annotations

from typing import Any

import pytest
from plone.app.testing import TEST_USER_ID
from plone.app.testing import logout
from plone.app.testing import setRoles

from collective.lancedb import declare as declare_module
from collective.lancedb import reasons
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.security.tokens import principal_tokens
from collective.lancedb.site import SearchHandle
from collective.lancedb.text.syntax import parse_catalog_text
from collective.lancedb.vector.service import RankedHits
from collective.lancedb.vector.service import ranked_hits
from collective.lancedb.vector.state import state_of
from plone import api

from .conftest import Site

pytestmark = pytest.mark.plone

BODIES = {
    "fruit": "apples and pears and plums",
    "search": "search results and permissions",
    "index": "the index of the search",
}


class Searching:
    """Three real documents, embedded with the fake model."""

    def __init__(self, site: Site) -> None:
        self.site = site
        portal = site.portal
        setRoles(portal, TEST_USER_ID, ["Manager"])
        # The test fixture has no workflow; private and published need one.
        api.portal.get_tool("portal_workflow").setDefaultChain(
            "simple_publication_workflow"
        )
        self.uids = {
            name: api.content.create(portal, "Document", id=name, title=name).UID()
            for name in BODIES
        }
        self.names = {uid: name for name, uid in self.uids.items()}
        # The creations' body versions are set when the index queue is
        # processed: before the rows that carry them are written.
        from Products.CMFCore.indexing import processQueue

        processQueue()
        site.setting("vector_enabled", True)
        site.write(
            *(site.doc(self.uids[name], 1, body) for name, body in BODIES.items())
        )
        site.tick()
        state = state_of(portal)
        assert state is not None and state.state == "ready"
        site.asked.clear()
        self.catalog = portal.portal_catalog
        self.handle = SearchHandle(
            backend=site.backend,
            table=site.documents,
            site_id=site.site_id,
            freshness=None,  # type: ignore[arg-type]
        )

    def search(self, text: str, mode: str, **filters: Any) -> RankedHits:
        request = SearchRequest(text=text, mode=mode, filters=filters)
        # As the search service does: the text of a vector search is not
        # parsed.
        parsed = None if mode == "vector" else parse_catalog_text(text)
        return ranked_hits(
            self.handle, self.catalog, request, parsed, principal_tokens(self.catalog)
        )

    def found(self, ranked: RankedHits) -> list[str]:
        return [self.names[hit.uid] for hit in ranked.hits]


@pytest.fixture
def searching(site: Site) -> Searching:
    return Searching(site)


def test_vector_mode_returns_the_documents_by_meaning(searching: Searching) -> None:
    ranked = searching.search("search", "vector")
    assert set(searching.found(ranked)) == set(BODIES)
    assert searching.found(ranked)[-1] == "fruit"
    assert set(ranked.spans) == set(searching.uids.values())
    assert not ranked.truncated
    # Real brains of the restricted catalog.
    assert ranked.hits[0].brain.getId in BODIES
    # The search's provider: local files only.
    assert searching.site.asked == [(searching.site.model.model_id, False)]


def test_hybrid_mode_uses_both_sides(searching: Searching) -> None:
    site = searching.site
    site.backend.script_matches(site.documents, [searching.uids["index"]])
    ranked = searching.search("search index", "hybrid")
    assert searching.found(ranked)[0] == "index"
    assert set(searching.found(ranked)) == set(BODIES)
    assert searching.uids["index"] not in ranked.spans


def test_filters_narrow_the_authorized_hits(searching: Searching) -> None:
    ranked = searching.search("search", "vector", portal_type="News Item")
    assert ranked.hits == ()
    ranked = searching.search("search", "vector", portal_type="Document")
    assert len(ranked.hits) == 3


def test_vector_mode_returns_only_authorized(searching: Searching) -> None:
    # The chunks say "Anonymous" (a prefilter that is out of date, or too
    # wide); only one of the documents is published. The catalog has the
    # last word.
    api.content.transition(searching.site.portal["fruit"], "publish")
    assert len(searching.search("search", "vector").hits) == 3
    logout()
    ranked = searching.search("search", "vector")
    assert searching.found(ranked) == ["fruit"]
    assert set(ranked.spans) == {searching.uids["fruit"]}


def test_hybrid_mode_returns_only_authorized(searching: Searching) -> None:
    site = searching.site
    api.content.transition(site.portal["fruit"], "publish")
    # The keyword side matched the two documents the user may not see.
    site.backend.script_matches(
        site.documents, [searching.uids["index"], searching.uids["search"]]
    )
    logout()
    ranked = searching.search("search", "hybrid")
    assert searching.found(ranked) == ["fruit"]


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_unavailable_site_refuses_and_declares(searching: Searching, mode: str) -> None:
    site = searching.site
    site.backend.script_matches(site.documents, [searching.uids["index"]])
    site.setting("vector_enabled", False)
    before = declare_module.counts().get(reasons.VECTOR_DISABLED, 0)
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search", mode)
    # Not answered as a keyword search instead.
    assert refused.value.reason == reasons.VECTOR_DISABLED
    assert declare_module.counts()[reasons.VECTOR_DISABLED] == before + 1
    assert site.backend.match_calls == []


def test_negation_gives_unsupported_syntax(searching: Searching) -> None:
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search -index", "hybrid")
    assert refused.value.reason == reasons.UNSUPPORTED_SYNTAX
    assert searching.site.asked == []


def test_vector_mode_takes_a_text_with_negation_as_a_sentence(
    searching: Searching,
) -> None:
    ranked = searching.search("search -index", "vector")
    assert set(searching.found(ranked)) == set(BODIES)
    assert searching.site.search_model.calls == [("query", ("search -index",))]


def test_building_table_gives_chunks_not_built(searching: Searching) -> None:
    # A table filled from empty does not answer.
    state = state_of(searching.site.portal)
    assert state is not None
    assert state.contract is not None
    state.start_building(state.contract, epoch=state.epoch_seen)
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search", "vector")
    assert refused.value.reason == reasons.CHUNKS_NOT_BUILT


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_a_table_being_compared_keeps_answering(
    searching: Searching, mode: str
) -> None:
    # Comparing the chunks with the documents does not take
    # the table away.
    state = state_of(searching.site.portal)
    assert state is not None
    state.missed = True
    assert state.restart_if_missed()
    assert state.scanning
    ranked = searching.search("search", mode)
    assert set(searching.found(ranked)) == set(BODIES)


def test_missing_chunks_table_is_a_reason_not_an_empty_answer(
    searching: Searching,
) -> None:
    searching.site.backend.drop_table(searching.site.chunks)
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search", "vector")
    assert refused.value.reason == reasons.LANCE_UNAVAILABLE


def test_too_long_query_gives_query_too_long(searching: Searching) -> None:
    text = " ".join(f"word{number}" for number in range(600))
    with pytest.raises(SearchUnavailable) as refused:
        searching.search(text, "vector")
    assert refused.value.reason == reasons.QUERY_TOO_LONG


def test_chunks_handle_is_refreshed_before_the_search(
    searching: Searching, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb import site as site_module

    calls: list[tuple[Any, Any]] = []
    refresh = site_module.refresh_extra_table

    def recording(handle: Any, table: Any, **kw: Any) -> Any:
        calls.append((handle, table))
        return refresh(handle, table, **kw)

    monkeypatch.setattr(site_module, "refresh_extra_table", recording)
    searching.search("search", "vector")
    # The writer publishes no version of the chunks table: a reader on
    # another host sees new chunks only through this.
    assert calls == [(searching.handle, searching.site.chunks)]
    calls.clear()
    # A search that is refused for its query does not get that far.
    with pytest.raises(SearchUnavailable):
        searching.search("search -index", "hybrid")
    assert calls == []


def test_a_search_loads_the_model_itself(searching: Searching) -> None:
    # The first vector search of a process that only searches finds the
    # model not loaded, and loads it from the local files.
    searching.site.search_model.engine_state = "not_loaded"
    ranked = searching.search("search", "vector")
    assert len(ranked.hits) == 3
    assert searching.site.search_model.engine_state == "loaded"


def test_unreadable_versions_inside_the_ranking_refuse_as_before(
    searching: Searching, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Raised by current.accepts while the vector side is collected: the
    # REST answer stays the refusal it was (lance_error, 503).
    from collective.lancedb.security.current import CurrentVersions
    from collective.lancedb.vector import service

    class Unreadable(dict):  # type: ignore[type-arg]
        def get(self, key: Any, default: Any = None) -> Any:
            raise OSError("bucket lost")

    real = service.current_versions

    def unreadable(site: Any) -> CurrentVersions:
        return CurrentVersions(Unreadable(), real(site).contract)

    monkeypatch.setattr(service, "current_versions", unreadable)
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search", "vector")
    assert refused.value.reason == reasons.LANCE_ERROR


def test_backend_error_of_the_authorization_is_a_reason_as_before(
    searching: Searching, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.errors import BackendUnavailable
    from collective.lancedb.security import authorizer

    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendUnavailable("raised while authorizing")

    monkeypatch.setattr(authorizer, "restricted_search", broken)
    with pytest.raises(SearchUnavailable) as refused:
        searching.search("search", "vector")
    assert refused.value.reason == reasons.LANCE_UNAVAILABLE


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("error", ["runtime", "filter", "too_many", "backend"])
def test_an_authorization_error_is_never_answered_by_keywords(
    searching: Searching, monkeypatch: pytest.MonkeyPatch, mode: str, error: str
) -> None:
    # Unlike the search page, the service answers in the mode asked for,
    # or not at all: the same errors that make the page answer by
    # keywords are raised or refused here.
    from collective.lancedb.backend.errors import BackendUnavailable
    from collective.lancedb.security import authorizer
    from collective.lancedb.security.authorizer import InvalidFilter
    from collective.lancedb.security.authorizer import TooManyCandidates

    raised = {
        "runtime": RuntimeError("x"),
        "filter": InvalidFilter("x"),
        "too_many": TooManyCandidates("x"),
        "backend": BackendUnavailable("x"),
    }[error]
    site = searching.site
    site.backend.script_matches(site.documents, [searching.uids["index"]])

    def broken(*args: Any, **kw: Any) -> Any:
        raise raised

    monkeypatch.setattr(authorizer, "restricted_search", broken)
    expected: type[Exception] = (
        SearchUnavailable if error == "backend" else type(raised)
    )
    with pytest.raises(expected):
        searching.search("search index", mode)
