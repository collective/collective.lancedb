"""The hybrid ranking of the site's search page, made by the full-text
index: a real catalog and real users, a fake backend and a fake model."""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Mapping
from typing import Any

import pytest
from BTrees.IIBTree import IISet
from DateTime import DateTime
from plone.app.testing import logout
from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb import site as site_module
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.catalog import index as index_module
from collective.lancedb.security import authorizer as authorizer_module
from collective.lancedb.security import restricted
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.vector.service import DEPTH

from .conftest import Lance
from .hybrid_world import BODIES  # noqa: F401
from .hybrid_world import MARKED
from .hybrid_world import World

pytestmark = [pytest.mark.plone, pytest.mark.usefixtures("hybrid_login")]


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


class LostAfterTheWords(StaleFor):
    """The version of one uid becomes unreadable once the keyword answer
    was read: only the ranking meets it."""

    armed = False

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        if not self.armed:
            return self.versions.get(key, default)
        return super().get(key, default)


def test_unreadable_versions_on_the_vector_side_refuse(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = index_module.current_versions
    backend = world.lance.entrance.backend
    real_match = backend.match_uids
    lost: list[LostAfterTheWords] = []

    def unreadable(site: Any) -> CurrentVersions:
        found = real(site)
        # Only "near", found by meaning alone, cannot be checked, and only
        # once the keyword answer was read: the ranking meets it.
        lost.append(LostAfterTheWords(found.versions, world.uids["near"]))
        return CurrentVersions(lost[-1], found.contract)

    def match_uids(*args: Any, **kw: Any) -> Any:
        found = real_match(*args, **kw)
        lost[-1].armed = True
        return found

    monkeypatch.setattr(index_module, "current_versions", unreadable)
    monkeypatch.setattr(backend, "match_uids", match_uids)
    assert world.search() == []
    assert lost and lost[-1].armed
    assert world.lance.declared == [reasons.LANCE_ERROR]


def test_failed_authorization_answers_by_keywords(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The authorization inside the ranking only: the catalog's own search
    # still checks the keyword answer (see test_site_search_fallback).
    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("the catalog failed")

    monkeypatch.setattr(restricted, "requery", broken)
    assert world.search() == world.ordered("search") == ["kw", "mid"]
    assert world.lance.declared == []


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
    # The dates are given in the query, as for a user who may not see
    # inactive content. Plone 6.0 does not apply show_inactive=False to a
    # manager (6.1 does), so that flag would test Plone, not this index.
    found = world.search(effectiveRange=DateTime(), portal_type="Document")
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


def test_backend_error_in_the_authorization_answers_by_keywords(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendUnavailable("raised while authorizing")

    monkeypatch.setattr(restricted, "requery", broken)
    assert world.search() == world.ordered("search") == ["kw", "mid"]
    assert world.lance.declared == []


def test_a_document_near_by_a_stale_chunk_only_is_not_found_by_meaning(
    world: World,
) -> None:
    # "near" is nearest by a chunk of an older body: no vector candidate.
    state = world.lance.entrance.backend._table(world.vector.chunks)
    for row in state.rows:
        if row["uid"] == world.uids["near"]:
            row["body_version"] += 1
    assert world.search() == ["mid", "kw", "far"]


class Order:
    """The catalog's order of the indexes, without a learnt plan: the
    full-text index first, or after every other index."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, first: bool) -> None:
        from Products.ZCatalog.Catalog import Catalog
        from Products.ZCatalog.plan import CatalogPlan

        self.asked: list[str] = []
        real_order = Catalog._sorted_search_indexes
        real_search = Catalog._search_index

        def order(catalog: Any, query: Any) -> list[str]:
            found = real_order(catalog, query)
            if "SearchableText" not in found:
                return found
            others = [name for name in found if name != "SearchableText"]
            return ["SearchableText", *others] if first else [*others, "SearchableText"]

        def search_index(
            catalog: Any, cr: Any, index_id: str, query: Any, rs: Any
        ) -> Any:
            self.asked.append(index_id)
            return real_search(catalog, cr, index_id, query, rs)

        monkeypatch.setattr(CatalogPlan, "plan", lambda plan: None)
        monkeypatch.setattr(Catalog, "_sorted_search_indexes", order)
        monkeypatch.setattr(Catalog, "_search_index", search_index)


@pytest.mark.parametrize("first", [True, False])
def test_the_catalogs_order_of_indexes_does_not_change_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    # A private document nearer than all: its chunk still says Anonymous.
    world.add({"secret": "search search search"}, publish=False)
    world.embed()
    order = Order(monkeypatch, first)
    logout()
    found = world.search(show_inactive=False)
    # Asked as the search page asks: ACL and dates before or after the
    # text index.
    position = order.asked.index("SearchableText")
    acl = order.asked.index("allowedRolesAndUsers")
    assert (position < acl) is first
    assert found == ["mid", "kw", "near", "far"]
