"""Vector search from the worker to the REST answer (spec 09-F3).

A real site, the real LanceDB, the real worker and the real ranking, with
a fake embedding model: the worker alone takes the site from absent to
building to ready, and @lancedb-search answers 503 until it is ready, then
200. Without a thread count the worker keeps its place and the search
still says chunks_not_built; a query that is too long changes no state.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.testing.zope import Browser
from tests.plone.catalog.test_end_to_end import World
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.maintenance.status import collect_status
from collective.lancedb.maintenance.status import plain
from collective.lancedb.search.service import SearchRequest
from collective.lancedb.search.service import SearchService
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.vector import service
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record
from collective.lancedb.vector.state import state_of

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

DOCUMENTS = 20
#: The documents and the site root, which Plone indexes too.
INDEXED = DOCUMENTS + 1


class Flow:
    def __init__(
        self,
        world: World,  # noqa: F811
        app: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.world = world
        self.app = app
        self.monkeypatch = monkeypatch
        self.model = FakeEmbeddingProvider(
            model_id=DEFAULT_MODEL, dimension=384, max_tokens=64, prefix_tokens=5
        )
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
        monkeypatch.setattr(
            vectorize, "shared_provider", lambda model_id, **kw: self.model
        )
        monkeypatch.setattr(
            service, "shared_provider", lambda model_id, **kw: self.model
        )
        monkeypatch.setenv(THREADS_ENV, "2")
        # A few documents per tick: the first embedding spans many ticks.
        monkeypatch.setattr(vectorize, "CURSOR_SCAN", 2)
        self.names = [f"doc{number:02d}" for number in range(DOCUMENTS)]
        for name in self.names:
            world.document(name, f"{name} harbor opening hours")
        world.tick_until("ready")
        world.drain(limit=60)
        portal = world.portal
        ensure_record(portal)
        portal.portal_registry["collective.lancedb.vector_enabled"] = True
        transaction.commit()

    @property
    def portal(self) -> Any:
        return self.world.portal

    def state(self) -> Any:
        transaction.begin()
        found = state_of(self.portal)
        assert found is not None
        return found

    def tick(self) -> bool:
        did = self.world.worker.tick()
        transaction.begin()
        return bool(did)

    def embedded(self) -> int:
        return sum(len(texts) for kind, texts in self.model.calls if kind == "passages")

    def rest(
        self, text: str, mode: str, *, anonymous: bool = False, **extra: Any
    ) -> tuple[int, dict[str, Any]]:
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.raiseHttpErrors = False
        if not anonymous:
            browser.addHeader(
                "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
            )
        browser.addHeader("Accept", "application/json")
        query = urlencode({"q": text, "mode": mode, **extra})
        browser.open(f"{self.portal.absolute_url()}/@lancedb-search?{query}")
        transaction.begin()
        return int(browser.headers["status"].split()[0]), json.loads(browser.contents)

    def ids(self, found: dict[str, Any]) -> list[str]:
        return [item["@id"].rsplit("/", 1)[-1] for item in found["items"]]


@pytest.fixture
def flow(
    world: World,  # noqa: F811
    functional: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Flow]:
    yield Flow(world, functional["app"], monkeypatch)


def until_ready(flow: Flow, limit: int = 80) -> list[str]:
    seen = [flow.state().state]
    for _ in range(limit):
        flow.tick()
        state = flow.state().state
        if state != seen[-1]:
            seen.append(state)
        if state == "ready":
            return seen
    raise AssertionError(f"not ready after {limit} ticks: {seen}")


def test_worker_alone_takes_vectors_to_ready_and_rest_follows(flow: Flow) -> None:
    """T1: absent, building, ready through IndexWorker.tick; 503 in between."""
    assert flow.state().state == "absent"
    for mode in ("vector", "hybrid"):
        code, found = flow.rest("harbor", mode)
        assert (code, found["error"]["reason"]) == (503, "chunks_not_built")
    flow.tick()
    assert flow.state().state == "building"
    building_answers = 0
    seen = ["absent", "building"]
    for _ in range(80):
        if flow.state().state == "ready":
            break
        for mode in ("vector", "hybrid"):
            code, found = flow.rest("harbor", mode)
            assert (code, found["error"]["reason"]) == (503, "chunks_not_built")
            building_answers += 1
        flow.tick()
    seen.append(flow.state().state)
    assert seen == ["absent", "building", "ready"]
    # The first embedding took several ticks, each asked over REST.
    assert building_answers >= 4
    assert flow.embedded() == INDEXED
    for mode in ("vector", "hybrid"):
        code, found = flow.rest("harbor opening", mode, b_size=25)
        assert code == 200, found
        assert found["mode"] == mode
        assert found["items_total"] is None
        assert set(flow.names) <= set(flow.ids(found))


def test_end_to_end_answer_has_excerpts_and_pages(flow: Flow) -> None:
    """From the worker's embedding to the REST 200: excerpts and pages."""
    until_ready(flow)
    code, first = flow.rest("doc03 harbor", "vector", b_size=5)
    assert code == 200
    assert len(first["items"]) == 5
    assert first["has_more"] is True
    for item in first["items"]:
        snippet = item["snippet"]
        assert snippet is not None, item["snippet_unavailable"]
        assert snippet["source"] == "body"
        assert snippet["highlights"] == []
    code, rest = flow.rest("doc03 harbor", "vector", b_start=5, b_size=100)
    assert code == 400  # deeper than 100 results
    code, rest = flow.rest("doc03 harbor", "vector", b_start=5, b_size=95)
    assert code == 200
    assert set(flow.names) <= set(flow.ids(first) + flow.ids(rest))


def test_building_without_threads_keeps_its_place(flow: Flow) -> None:
    """T2: building and no thread count; the worker waits, the search says
    chunks_not_built, and the worker alone finishes once the count is back."""
    for _ in range(3):
        flow.tick()
    state = flow.state()
    assert state.state == "building"
    cursor, pending = state.cursor_uid, set(state.pending)
    embedded = flow.embedded()
    assert 0 < embedded < INDEXED
    flow.monkeypatch.delenv(THREADS_ENV)
    for _ in range(5):
        # Nothing to do: the worker does not spin on it.
        assert flow.tick() is False
    state = flow.state()
    assert state.state == "building"
    assert (state.cursor_uid, set(state.pending)) == (cursor, pending)
    assert flow.embedded() == embedded
    code, found = flow.rest("harbor", "vector")
    assert (code, found["error"]["reason"]) == (503, "chunks_not_built")
    flow.monkeypatch.setenv(THREADS_ENV, "2")
    assert until_ready(flow)[-1] == "ready"
    assert flow.embedded() == INDEXED


def test_too_long_query_changes_no_state(flow: Flow) -> None:
    """T3: the status and the worker's status are the same before and after
    a query that is too long, and the next edit is embedded as usual."""
    until_ready(flow)
    flow.tick()  # settle the last round
    before = plain(collect_status(flow.portal).values["vector"])
    worker_before = plain(flow.world.worker.status())
    words = " ".join(f"word{number}" for number in range(80))
    code, found = flow.rest(words, "hybrid")
    assert (code, found["error"]["reason"]) == (503, "query_too_long")
    # The same refusal in a transaction that is committed: nothing kept.
    with pytest.raises(SearchUnavailable) as raised:
        SearchService(flow.portal).search(SearchRequest(text=words, mode="vector"))
    assert raised.value.reason == "query_too_long"
    transaction.commit()
    assert plain(collect_status(flow.portal).values["vector"]) == before
    assert plain(flow.world.worker.status()) == worker_before
    embedded = flow.embedded()
    doc = flow.portal["doc05"]
    doc.title = "doc05 ferry timetable"
    doc.reindexObject()
    transaction.commit()
    for _ in range(10):
        flow.tick()
    assert not len(flow.state().pending)
    assert flow.embedded() == embedded + 1
    code, found = flow.rest("ferry timetable", "hybrid")
    assert code == 200
    assert "doc05" in flow.ids(found)


def test_document_taken_from_anonymous_users_is_never_shown(flow: Flow) -> None:
    """R1: right after a document's permissions are taken away, before the
    worker has updated its vectors (they still carry Anonymous), anonymous
    users do not find it in either vector mode: the catalog's final check
    drops it. Nor after the worker has updated them."""
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.site import site_id_of
    from plone import api

    until_ready(flow)
    portal = flow.portal
    # plone.restapi's profile grants this; the test layer does not apply it.
    portal.manage_permission(
        "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
    )
    transaction.commit()
    hidden = portal["doc07"]
    uid = hidden.UID()
    chunks = chunks_table_name(site_id_of(portal))
    before = flow.world.backend.chunk_generations(chunks, [uid])
    for mode in ("vector", "hybrid"):
        code, found = flow.rest("doc07 harbor", mode, anonymous=True)
        assert code == 200, found
        assert "doc07" in flow.ids(found)

    api.content.transition(hidden, "retract")
    transaction.commit()
    # The worker has not run: the vectors still carry the old permissions.
    assert flow.world.backend.chunk_generations(chunks, [uid]) == before
    for mode in ("vector", "hybrid"):
        code, found = flow.rest("doc07 harbor", mode, anonymous=True)
        assert code == 200, found
        assert "doc07" not in flow.ids(found)
        assert "doc03" in flow.ids(found)  # the others are still found
    # Its owner still finds it.
    code, found = flow.rest("doc07 harbor", "vector")
    assert "doc07" in flow.ids(found)

    for _ in range(5):
        flow.tick()
    assert flow.world.backend.chunk_generations(chunks, [uid]) != before
    for mode in ("vector", "hybrid"):
        code, found = flow.rest("doc07 harbor", mode, anonymous=True)
        assert code == 200, found
        assert "doc07" not in flow.ids(found)


def test_vector_check_after_a_rollback_does_not_trust_the_rows(flow: Flow) -> None:
    """08-F2: comparing the vectors with the rows taken back says nothing
    about the rows' text; the snippets stay hidden until a whole build."""
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import ensure_writer_state
    from collective.lancedb.maintenance import actions
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.maintenance import rebuild

    until_ready(flow)
    portal = flow.portal
    old = manifest.active_table(portal)
    rebuild.start(portal, now=1.0)
    transaction.commit()
    for _ in range(60):
        flow.tick()
        if manifest.active_table(portal) != old:
            break
    assert manifest.active_table(portal) != old
    for _ in range(10):
        flow.tick()
    rebuild.rollback(
        portal, flow.world.backend, ensure_writer_state(portal), now=time.time()
    )
    transaction.commit()
    flow.tick()
    # The vectors are checked again, with the table answering.
    assert (flow.state().state, flow.state().scanning) == ("ready", True)
    for _ in range(80):
        flow.tick()
        if not flow.state().scanning:
            break
    assert (flow.state().state, flow.state().scanning) == ("ready", False)
    assert get_outbox(portal).rows_untrusted()
    code, found = flow.rest("doc03 harbor", "keyword")
    assert code == 200
    assert found["items"]
    assert all(item["snippet"] is None for item in found["items"])
    # A whole build ends it.
    actions.run(portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(80):
        flow.tick()
        if get_outbox(portal).build_progress() is None:
            break
    assert not get_outbox(portal).rows_untrusted()


def test_document_deleted_after_a_switch_leaves_no_chunks_after_the_build(
    flow: Flow,
) -> None:
    """A document deleted after a switch comes back with the older table
    on a rollback, and the comparison of the vectors embeds it again. The
    whole build afterwards deletes its row (it is not in the catalog), and
    the deletion reaches its chunks as any deletion does."""
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.state import ensure_writer_state
    from collective.lancedb.maintenance import actions
    from collective.lancedb.maintenance import manifest
    from collective.lancedb.maintenance import rebuild
    from collective.lancedb.site import site_id_of
    from plone import api

    until_ready(flow)
    portal = flow.portal
    backend = flow.world.backend
    site_id = site_id_of(portal)
    chunks = chunks_table_name(site_id)
    old = manifest.active_table(portal)
    rebuild.start(portal, now=1.0)
    transaction.commit()
    for _ in range(60):
        flow.tick()
        if manifest.active_table(portal) != old:
            break
    gone = portal["doc07"].UID()
    kept = portal["doc03"].UID()
    api.content.delete(obj=portal["doc07"])
    transaction.commit()
    for _ in range(10):
        flow.tick()
    rebuild.rollback(portal, backend, ensure_writer_state(portal), now=time.time())
    transaction.commit()
    until_ready(flow)  # the vectors compared with the rows taken back

    def live() -> set[str]:
        table = manifest.active_table(portal)
        backend.refresh(table)
        return {uid for uid, _ in backend.row_keys(table, site_id)}

    assert gone in live()  # back, with its text

    actions.run(portal, "reindex_all", now=time.time())
    transaction.commit()
    for _ in range(80):
        flow.tick()
        if get_outbox(portal).build_progress() is None:
            break
    for _ in range(20):
        flow.tick()
    assert not get_outbox(portal).rows_untrusted()
    assert gone not in live()
    backend.refresh(chunks)
    assert backend.chunk_generations(chunks, [gone]) == {}
    # The documents the catalog has keep their rows and chunks.
    assert kept in live()
    assert kept in backend.chunk_generations(chunks, [kept])
