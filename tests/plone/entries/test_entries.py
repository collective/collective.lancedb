"""Every entry point in every state: the index's answer, or nothing and a
reason; never every document."""

from __future__ import annotations

from pathlib import Path
from tempfile import gettempdir

import pytest
from tests.versions import EVERY_UID

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.store import StoreMisconfigured
from collective.lancedb.text.fulltext import INCOMPLETE

from .conftest import PUBLIC
from .conftest import Site
from .entries import ENTRIES
from .entries import Entry

pytestmark = [
    pytest.mark.plone,
    # Plone's own templates call a deprecated helper.
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

EVERYTHING = sorted(PUBLIC)


def run(site: Site, entry: Entry, text: str = "kumquat") -> object:
    if entry.name == "15" and not hasattr(site.portal, "queryCatalog"):
        pytest.skip("the queryCatalog script exists in Plone 6.0 only")
    return entry.run(site, text)


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_hit_comes_from_the_backend(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    answer = run(site, entry)
    assert answer.ids == [entry.target], answer
    assert answer.header is None


def assert_nothing(answer: object, reason: str | None) -> None:
    assert answer.ids == [], answer
    assert answer.ids != EVERYTHING
    if reason is None:
        assert answer.header is None, answer
    else:
        assert answer.header is not None and reason in answer.header.split(","), answer


REST = {"4", "6"}


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_no_hit_is_empty_not_everything(site: Site, entry: Entry) -> None:
    site.match()
    assert_nothing(run(site, entry), None)


@pytest.mark.parametrize("state", ["not_built", "building", None])
@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_not_built_is_empty_and_declared(
    site: Site, entry: Entry, state: str | None
) -> None:
    site.match(entry.target)
    site.marker(state)
    answer = run(site, entry)
    assert_nothing(answer, "not_built")
    assert answer.no_store
    assert answer.status == (503 if entry.name in REST else 200)


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_build_failed_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    site.marker("failed")
    assert_nothing(run(site, entry), "build_failed")


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_backend_unavailable_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    site.error = BackendUnavailable("x")
    assert_nothing(run(site, entry), "lance_unavailable")


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_store_misconfigured_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    site.error = StoreMisconfigured("x")
    answer = run(site, entry)
    assert_nothing(answer, "store_misconfigured")
    assert "lance_unavailable" not in (answer.header or "")
    assert answer.status == (503 if entry.name in REST else 200)


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_backend_error_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target, error=BackendReadError("x"))
    assert_nothing(run(site, entry), "lance_error")


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_incomplete_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target, reason=INCOMPLETE)
    assert_nothing(run(site, entry), "incomplete")


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_role_none_is_empty_and_declared(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    with use_settings(
        Settings(role=Role.NONE, uri=None, client_home=Path(gettempdir()))
    ):
        assert_nothing(run(site, entry), "role_none")


@pytest.mark.parametrize(
    ("text", "reason"),
    [("NOT kumquat", "parse_error"), ("kumquat ? b", "unsupported_syntax")],
)
@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_bad_expression_is_empty_and_declared(
    site: Site, entry: Entry, text: str, reason: str
) -> None:
    site.match(entry.target)
    answer = run(site, entry, text)
    assert answer.ids != EVERYTHING
    if entry.munges:
        # The entry turns the expression into words before the catalog.
        assert answer.ids == [entry.target]
        assert answer.header is None
    elif entry.name == "13":
        # Each element of the URL is searched; the bad one is declared.
        assert reason in (answer.header or "")
    else:
        assert_nothing(answer, reason)
        assert answer.status == 200


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_private_document_is_stopped_by_the_prefilter(site: Site, entry: Entry) -> None:
    site.match("private")
    answer = run(site, entry)
    assert answer.ids == []
    (table, predicate, node) = site.backend.match_calls[-1]
    assert predicate.acl == Tokens(("Anonymous",))
    # Stage one itself dropped it: the backend's answer to that call.
    answer = site.backend.match_uids(table, predicate, node, current=EVERY_UID)
    assert site.uids["private"] not in answer.ranks


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_private_document_is_stopped_by_the_catalog(site: Site, entry: Entry) -> None:
    # LanceDB's row still says public: the catalog drops the document.
    site.write_row("private", acl=("Anonymous",))
    site.match("private")
    assert run(site, entry).ids == []


@pytest.mark.parametrize("entry", ENTRIES, ids=str)
def test_stale_index_answers_and_declares(site: Site, entry: Entry) -> None:
    site.match(entry.target)
    site.freshness.state = "stale"
    answer = run(site, entry)
    assert answer.ids == [entry.target]
    assert answer.header == "stale_index"
    assert answer.no_store
    assert answer.status == 200
