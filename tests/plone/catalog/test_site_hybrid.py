"""The hybrid ranking of the site's search page, made by the full-text
index: a real catalog and real users, a fake backend and a fake model."""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Mapping
from typing import Any

import pytest
from BTrees.IIBTree import IISet
from DateTime import DateTime
from plone.app.testing import TEST_USER_ID
from plone.app.testing import TEST_USER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.app.testing import setRoles
from tests.plone.vector.conftest import Site as VectorSite
from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb import site as site_module
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.catalog import index as index_module
from collective.lancedb.security import authorizer as authorizer_module
from collective.lancedb.security import restricted
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.service import DEPTH
from collective.lancedb.vector.state import state_of
from plone import api

from .conftest import Lance

pytestmark = pytest.mark.plone

BODIES = {
    "kw": "apples",
    "near": "search search",
    "mid": "search results",
    "far": "search pears plums",
}


class World:
    """Documents written to the fake backend, embedded with the fake model,
    and found by the words in the order of ``match``."""

    def __init__(self, lance: Lance, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lance = lance
        self.portal = lance.portal
        self.catalog = lance.catalog
        api.portal.get_tool("portal_workflow").setDefaultChain(
            "simple_publication_workflow"
        )
        self.vector = VectorSite(self.portal, monkeypatch)
        # One backend: the one behind the search entrance.
        self.vector.backend = lance.entrance.backend
        self.vector.setting("vector_enabled", True)
        self.vector.setting("site_search_mode", "hybrid")
        self.uids: dict[str, str] = {}

    def add(
        self, bodies: Mapping[str, str], *, publish: bool = True, **kw: Any
    ) -> None:
        from Products.CMFCore.indexing import processQueue

        for name in bodies:
            doc = api.content.create(
                self.portal, kw.get("type", "Document"), id=name, title=name
            )
            if publish:
                api.content.transition(doc, "publish")
            if "effective" in kw:
                doc.setEffectiveDate(kw["effective"])
                doc.reindexObject()
            self.uids[name] = doc.UID()
        processQueue()
        self.vector.write(
            *(
                self.vector.doc(self.uids[name], 1, body)
                for name, body in bodies.items()
            )
        )

    def embed(self) -> None:
        for _ in range(50):
            self.vector.tick()
            state = state_of(self.portal)
            if state is not None and state.state == "ready":
                break
        assert state is not None and state.state == "ready"

    def match(self, *names: str) -> None:
        self.lance.match(*(self.uids[name] for name in names))

    def search(self, text: str = "search", **query: Any) -> list[str]:
        marked = {"query": text, "lancedb_mode": "hybrid"}
        return [
            b.getId for b in self.catalog.searchResults(SearchableText=marked, **query)
        ]

    def scored(self, text: Any, **query: Any) -> list[tuple[str, int]]:
        return [
            (b.getId, b.data_record_score_)
            for b in self.catalog.searchResults(SearchableText=text, **query)
        ]

    def ordered(self, text: Any, **query: Any) -> list[str]:
        """The ids in the catalog's order. The scores themselves are not
        compared: ZCatalog adds one for every set it intersects them with,
        and its query plan decides how many come after the text index."""
        return [
            b.getId for b in self.catalog.searchResults(SearchableText=text, **query)
        ]


@pytest.fixture(autouse=True)
def manager_again(lance: Lance) -> Iterator[None]:
    yield
    login(lance.portal, TEST_USER_NAME)
    setRoles(lance.portal, TEST_USER_ID, ["Manager"])


@pytest.fixture
def world(lance: Lance, monkeypatch: pytest.MonkeyPatch) -> World:
    found = World(lance, monkeypatch)
    found.add(BODIES)
    found.embed()
    found.match("kw", "mid")
    lance.declared.clear()
    return found


MARKED = {"query": "search", "lancedb_mode": "hybrid"}


def test_hybrid_ranking_fuses_both_sides(world: World) -> None:
    # Nearest first: near, mid, far, kw. Fused: mid 1/(60+2) + 1/(60+2),
    # kw 1/(60+1) + 1/(60+4), near 1/(60+1), far 1/(60+3).
    assert world.search() == ["mid", "kw", "near", "far"]
    scores = [score for _, score in world.scored(MARKED)]
    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == len(scores)
    assert world.lance.declared == []


def test_keyword_setting_changes_nothing(world: World) -> None:
    keyword = world.ordered("search")
    world.vector.setting("site_search_mode", "keyword")
    assert world.ordered(MARKED) == keyword == ["kw", "mid"]


def test_keyword_matches_are_never_lost(world: World) -> None:
    assert {"kw", "mid"} <= set(world.search())


@pytest.mark.parametrize(
    "query",
    [
        {"UID": "UIDS"},
        {"sort_on": "sortable_title"},
    ],
)
def test_named_uids_or_a_sort_keep_the_keyword_ranking(
    world: World, query: dict[str, Any]
) -> None:
    if query.get("UID") == "UIDS":
        query = {"UID": list(world.uids.values())}
    keyword = world.ordered("search", **query)
    assert world.ordered(MARKED, **query) == keyword


def test_unrestricted_search_keeps_the_keyword_ranking(world: World) -> None:
    found = world.catalog.unrestrictedSearchResults(SearchableText=MARKED)
    assert sorted(b.getId for b in found) == ["kw", "mid"]


@pytest.mark.parametrize(
    "breaking",
    ["disabled", "negation", "embedding", "chunks", "not_built"],
)
def test_unavailable_vector_search_answers_by_keywords(
    world: World, monkeypatch: pytest.MonkeyPatch, breaking: str
) -> None:
    text = "search"
    if breaking == "disabled":
        world.vector.setting("vector_enabled", False)
    elif breaking == "negation":
        text = "search -apples"
    elif breaking == "embedding":
        world.vector.search_model._fail_on = ("search",)
    elif breaking == "chunks":

        def gone(*args: Any, **kw: Any) -> Any:
            raise BackendUnavailable("the chunks table is gone")

        monkeypatch.setattr(site_module, "refresh_extra_table", gone)
    else:
        from collective.lancedb.vector.state import remove_record

        remove_record(world.portal)
    keyword = world.ordered(text)
    marked = {"query": text, "lancedb_mode": "hybrid"}
    assert world.ordered(marked) == keyword == ["kw", "mid"]
    # A whole keyword answer: nothing is declared, no notice is shown.
    assert world.lance.declared == []


class StaleFor(Mapping[str, int]):
    """Body versions that cannot be read for one uid."""

    def __init__(self, versions: Any, uid: str) -> None:
        self.versions, self.uid = versions, uid

    def __getitem__(self, key: str) -> int:
        return int(self.versions[key])

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        if key == self.uid:
            raise OSError("bucket lost")
        return self.versions.get(key, default)

    def __iter__(self) -> Iterator[str]:
        return iter(self.versions)

    def __len__(self) -> int:
        return len(self.versions)


def test_unreadable_versions_on_the_vector_side_refuse(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = index_module.current_versions

    def unreadable(site: Any) -> CurrentVersions:
        found = real(site)
        # Only "near", found by meaning alone, cannot be checked.
        return CurrentVersions(
            StaleFor(found.versions, world.uids["near"]), found.contract
        )

    monkeypatch.setattr(index_module, "current_versions", unreadable)
    assert world.search() == []
    assert world.lance.declared == [reasons.LANCE_ERROR]


def test_failed_authorization_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("the catalog failed")

    monkeypatch.setattr(restricted, "requery", broken)
    assert world.search() == []
    assert world.lance.declared == [reasons.LANCE_ERROR]


def test_conflict_error_in_the_authorization_is_raised(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def conflict(*args: Any, **kw: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(restricted, "requery", conflict)
    with pytest.raises(ConflictError):
        world.search()


def test_hidden_near_documents_do_not_take_the_vector_places(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(lance, monkeypatch)
    # More private documents than the vector side keeps, nearer than the
    # one the searcher may see; their chunks still say "Anonymous" (an ACL
    # change not yet written), so LanceDB returns them as candidates.
    hidden = {f"hidden{number:03d}": "search search" for number in range(DEPTH + 1)}
    world.add(hidden, publish=False)
    world.add({"seen": "search results"})
    world.embed()
    world.match()
    logout()
    assert world.search() == ["seen"]


def test_hidden_near_documents_need_the_authorization_before_ranking(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same world with the authorization of the candidates taken out:
    # the hidden documents use every place and the visible one is lost.
    # Shows that the test above sees the authorization before ranking.
    class PassThrough:
        def __init__(self, catalog: Any, query: Any) -> None:
            self.catalog = catalog

        def authorize(self, uids: Any, *, filters: Any) -> list[Any]:
            from collective.lancedb.security.authorizer import AuthorizedHit

            brains = {
                b.UID: b for b in self.catalog.unrestrictedSearchResults(UID=uids)
            }
            return [AuthorizedHit(uid, brains[uid]) for uid in uids if uid in brains]

    monkeypatch.setattr(authorizer_module, "QueryAuthorizer", PassThrough)
    world = World(lance, monkeypatch)
    hidden = {f"hidden{number:03d}": "search search" for number in range(DEPTH + 1)}
    world.add(hidden, publish=False)
    world.add({"seen": "search results"})
    world.embed()
    world.match()
    logout()
    assert world.search() == []


def test_conditions_of_the_page_reach_the_candidates(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(lance, monkeypatch)
    world.add({"future": "search search"}, effective=DateTime() + 10)
    world.add({"news": "search search"}, type="News Item")
    world.add({"seen": "search results"})
    world.embed()
    world.match()
    # As the search page asks: dates applied even for a manager.
    found = world.search(show_inactive=False, portal_type="Document")
    assert found == ["seen"]


def test_requery_keeps_the_dates_and_conditions_of_the_query(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(lance, monkeypatch)
    world.add({"future": "x"}, effective=DateTime() + 10)
    world.add({"news": "x"}, type="News Item")
    world.add({"seen": "x"})
    query = {
        "allowedRolesAndUsers": ["Manager", "Anonymous"],
        "effectiveRange": DateTime(),
        "portal_type": "Document",
        "SearchableText": {"query": "x", "lancedb_mode": "hybrid"},
        "sort_on": "relevance",
        "b_size": 1,
    }
    before = dict(query)
    found = restricted.requery(world.catalog, query, list(world.uids.values()))
    assert [b.getId for b in found] == ["seen"]
    assert query == before
    # The user's ACL is set again: an anonymous user gets no private one.
    world.add({"private": "x"}, publish=False)
    logout()
    found = restricted.requery(
        world.catalog,
        {"allowedRolesAndUsers": ["Manager"], "effectiveRange": DateTime()},
        list(world.uids.values()),
    )
    assert sorted(b.getId for b in found) == ["news", "seen"]


def test_ranking_does_not_depend_on_the_indexes_before_it(world: World) -> None:
    # The catalog may ask this index first or last; what it was handed
    # does not change the ranking.
    index = world.catalog._catalog.getIndex("SearchableText")
    request = {
        "SearchableText": MARKED,
        "allowedRolesAndUsers": ["Manager", "Anonymous"],
    }
    first, _ = index._apply_index(dict(request))
    rids = list(first.keys())
    later, _ = index._apply_index(dict(request), IISet(rids[:1]))
    assert list(first.items()) == list(later.items())


@pytest.mark.slow
def test_both_sides_are_kept_whole(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(lance, monkeypatch)
    words = {f"k{number:03d}": "apples" for number in range(DEPTH)}
    meaning = {f"v{number:03d}": f"search v{number:03d}" for number in range(DEPTH)}
    world.add(words)
    world.add(meaning)
    world.embed()
    # Found by the words only: no chunks.
    world.vector.backend.delete_chunks(
        world.vector.chunks, [world.uids[n] for n in words]
    )
    world.match(*words)
    found = world.search()
    assert len(found) == 2 * DEPTH
    assert set(found) == {*words, *meaning}
