"""The search page's hybrid ranking failing unexpectedly: answered by the
keyword answer already read and checked, through the real catalog, whose
own conditions and authorization still apply to it."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from DateTime import DateTime
from plone.app.testing import logout
from ZODB.POSException import ConflictError
from ZODB.POSException import ReadConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.catalog import index as index_module
from collective.lancedb.search.explain import explain_site_search
from collective.lancedb.security import restricted
from collective.lancedb.security.authorizer import InvalidFilter
from collective.lancedb.security.authorizer import TooManyCandidates
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.site import active_table
from collective.lancedb.vector.service import site_search_counts
from plone import api

from .conftest import Lance
from .hybrid_world import World
from .test_site_hybrid import Order
from .test_site_hybrid import StaleFor

pytestmark = [
    pytest.mark.plone,
    pytest.mark.usefixtures("hybrid_login", "site_search_counts"),
]

#: Put in the message of the errors raised below: never logged.
MARK = "MARK-7f3a /plone/secret body of the secret"
#: The ids every keyword answer below may give an anonymous user.
VISIBLE = ["kw", "mid"]


class Mixed(World):
    """Found by the words, in this order: a private document whose rows
    still say Anonymous (an ACL change not yet written), a visible one, one
    not yet effective, a News Item, one in a folder, another visible one.
    ``near`` is found by meaning only."""

    def __init__(self, lance: Lance, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(lance, monkeypatch)
        self.add({"secret": "search search search"}, publish=False)
        self.add({"kw": "apples"})
        self.add({"future": "search results"}, effective=DateTime() + 10)
        self.add({"news": "search results"}, type="News Item")
        self.add_in_folder("deep", "search results")
        self.add({"mid": "search results", "near": "search search"})
        self.embed()
        self.match("secret", "kw", "future", "news", "deep", "mid")
        lance.declared.clear()

    def add_in_folder(self, name: str, body: str) -> None:
        from Products.CMFCore.indexing import processQueue

        folder = api.content.create(self.portal, "Folder", id="folder", title="f")
        api.content.transition(folder, "publish")
        doc = api.content.create(folder, "Document", id=name, title=name)
        api.content.transition(doc, "publish")
        self.uids[name] = doc.UID()
        processQueue()
        self.vector.write(self.vector.doc(self.uids[name], 1, body))

    def conditions(self) -> dict[str, Any]:
        """The conditions the documents above are outside of."""
        return {
            "portal_type": "Document",
            "path": {"query": "/".join(self.portal.getPhysicalPath()), "depth": 1},
        }

    def keyword(self) -> list[str]:
        """The keyword answer: the same query without the hybrid mark."""
        return self.ordered("search", **self.conditions())

    def hybrid(self) -> list[str]:
        return self.search(**self.conditions())


@pytest.fixture
def mixed(lance: Lance, monkeypatch: pytest.MonkeyPatch, hybrid_login: None) -> Mixed:
    return Mixed(lance, monkeypatch)


def break_requery(
    monkeypatch: pytest.MonkeyPatch, error: Exception, *, after: int = 0
) -> list[int]:
    """The authorization inside the ranking fails, after ``after`` calls
    that work; the catalog's own search is left as it is."""
    real = restricted.requery
    calls: list[int] = []

    def requery(*args: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) > after:
            raise error
        return real(*args, **kw)

    monkeypatch.setattr(restricted, "requery", requery)
    return calls


ERRORS = {
    "runtime": RuntimeError(MARK),
    "backend": BackendUnavailable(MARK),
    "filter": InvalidFilter(MARK),
    "too_many": TooManyCandidates(MARK),
}


# -- the answer ----------------------------------------------------------------


@pytest.mark.parametrize("first", [True, False])
def test_the_ranking_finds_what_the_words_do_not(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    Order(monkeypatch, first)
    logout()
    assert mixed.keyword() == VISIBLE
    found = mixed.hybrid()
    assert set(found) == {*VISIBLE, "near"}
    assert mixed.lance.declared == []


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("error", list(ERRORS))
def test_a_failed_ranking_gives_the_keyword_answer(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch, first: bool, error: str
) -> None:
    order = Order(monkeypatch, first)
    logout()
    keyword = mixed.keyword()
    calls = break_requery(monkeypatch, ERRORS[error])
    order.asked.clear()
    found = mixed.hybrid()
    assert calls
    # Only the documents the user may see within the conditions, in the
    # order of the words; nothing found by meaning.
    assert found == keyword == VISIBLE
    # Asked as the search page asks: the ACL before or after the text.
    position = order.asked.index("SearchableText")
    assert (position < order.asked.index("allowedRolesAndUsers")) is first
    # A whole answer: nothing is declared.
    assert mixed.lance.declared == []


@pytest.mark.parametrize("first", [True, False])
def test_a_ranking_failing_half_way_leaves_nothing_of_the_vectors(
    mixed: Mixed,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    first: bool,
) -> None:
    Order(monkeypatch, first)
    logout()
    # The vector side is authorized; the keyword side's authorization fails.
    calls = break_requery(monkeypatch, RuntimeError(MARK), after=1)
    with caplog.at_level(logging.WARNING):
        found = mixed.hybrid()
        explained = explain_site_search(
            mixed.portal,
            {"SearchableText": {"query": "search", "lancedb_mode": "hybrid"}}
            | mixed.conditions(),
        )
    assert len(calls) >= 2
    assert found == VISIBLE
    assert explained.mode == "keyword"
    assert explained.fallback_reason == reasons.LANCE_ERROR
    assert [item.uid for item in explained.items] == [
        mixed.uids[name] for name in VISIBLE
    ]
    for item in explained.items:
        assert item.part == "keyword"
        assert item.vector_rank is None
        assert item.vector_distance is None
        assert item.fused_score is None
    # The type of the error, never its message.
    assert "site search answered by keywords (RuntimeError)" in caplog.text
    assert "MARK-7f3a" not in caplog.text
    assert "secret" not in caplog.text


# -- the catalog's own conditions -------------------------------------------------


@pytest.mark.parametrize("first", [True, False])
def test_a_failing_condition_index_is_not_left_out(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    from Products.PluginIndexes.unindex import UnIndex

    Order(monkeypatch, first)
    real = UnIndex.query_index

    def query_index(index: Any, record: Any, resultset: Any = None) -> Any:
        if index.id == "portal_type":
            raise RuntimeError(MARK)
        return real(index, record, resultset)

    monkeypatch.setattr(UnIndex, "query_index", query_index)
    logout()
    # The ranking fails with it (its authorization asks the same index);
    # the catalog does not answer without the condition.
    with pytest.raises(RuntimeError):
        mixed.hybrid()


# -- what is not answered by keywords ------------------------------------------


@pytest.mark.parametrize("error", [ConflictError(), ReadConflictError()])
def test_a_conflict_in_the_ranking_is_raised(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    break_requery(monkeypatch, error)
    with pytest.raises(ConflictError):
        mixed.hybrid()
    assert site_search_counts() == (0, {})


class LostAfterTheWords(StaleFor):
    """The version of one uid becomes unreadable once the keyword answer
    was read: only the ranking meets it."""

    armed = False

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        if not self.armed:
            return self.versions.get(key, default)
        return super().get(key, default)


def test_unreadable_versions_in_the_ranking_still_refuse(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = index_module.current_versions
    backend = mixed.lance.entrance.backend
    real_match = backend.match_uids
    lost: list[LostAfterTheWords] = []

    def unreadable(site: Any) -> CurrentVersions:
        found = real(site)
        # Only "near", found by meaning alone, cannot be checked.
        lost.append(LostAfterTheWords(found.versions, mixed.uids["near"]))
        return CurrentVersions(lost[-1], found.contract)

    def match_uids(*args: Any, **kw: Any) -> Any:
        found = real_match(*args, **kw)
        lost[-1].armed = True
        return found

    monkeypatch.setattr(index_module, "current_versions", unreadable)
    monkeypatch.setattr(backend, "match_uids", match_uids)
    assert mixed.hybrid() == []
    assert lost and lost[-1].armed
    assert mixed.lance.declared == [reasons.LANCE_ERROR]
    assert site_search_counts() == (0, {})


@pytest.mark.parametrize("keyword", ["error", "incomplete"])
def test_a_refused_keyword_side_is_not_brought_back(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch, keyword: str
) -> None:
    backend = mixed.lance.entrance.backend
    table = active_table(mixed.portal)
    uids = [mixed.uids[name] for name in VISIBLE]
    if keyword == "error":
        backend.script_matches(table, uids, error=BackendUnavailable(MARK))
        reason = reasons.LANCE_UNAVAILABLE
    else:
        backend.script_matches(table, uids, reason=reasons.LANCE_TIMEOUT)
        reason = reasons.LANCE_TIMEOUT
    break_requery(monkeypatch, RuntimeError(MARK))
    assert mixed.hybrid() == []
    assert mixed.lance.declared == [reason]


def test_an_older_body_is_not_brought_back(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The row of "kw" holds an older body than the site's.
    state = mixed.lance.entrance.backend._table(active_table(mixed.portal))
    for row in state.rows:
        if row["uid"] == mixed.uids["kw"]:
            row["body_version"] -= 1
    logout()
    assert mixed.keyword() == ["mid"]
    break_requery(monkeypatch, RuntimeError(MARK))
    assert mixed.hybrid() == ["mid"]


# -- the counts -------------------------------------------------------------------


def test_a_fallback_is_counted_once_as_a_lance_error(
    mixed: Mixed, monkeypatch: pytest.MonkeyPatch
) -> None:
    mixed.hybrid()
    assert site_search_counts() == (1, {})
    break_requery(monkeypatch, RuntimeError(MARK))
    mixed.hybrid()
    assert site_search_counts() == (1, {reasons.LANCE_ERROR: 1})
