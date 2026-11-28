"""Two questions kept apart (09-F3): may a search be answered, and may the
worker go on. The worker is seen through ``vectorize.tick``, the search
through ``search_unavailable_reason`` and ``ranked_hits``."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from zope.annotation.interfaces import IAnnotations

from collective.lancedb import reasons
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.search.service import SearchUnavailable
from collective.lancedb.vector import availability
from collective.lancedb.vector import service
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.service import search_unavailable_reason
from collective.lancedb.vector.state import KEY
from collective.lancedb.vector.state import state_of

from .conftest import Site
from .test_ranked_hits_site import Searching

pytestmark = pytest.mark.plone


def search_reason(site: Site) -> str | None:
    return search_unavailable_reason(site.portal, load=True)


def test_absent_to_building_to_ready_advances_while_search_gets_503(site: Site) -> None:
    # Everything a worker needs is there: the library, the threads, the model.
    site.setting("vector_enabled", True)
    site.write(*(site.doc(f"d{number:02d}") for number in range(20)))
    state = state_of(site.portal)
    assert state is not None and state.state == "absent"
    # The search is refused for the very state in which the worker works.
    assert search_reason(site) == reasons.CHUNKS_NOT_BUILT
    states = []
    for _ in range(10):
        report = site.tick()
        states.append(state.state)
        assert report.unavailable is None
        if state.state == "ready":
            break
        assert report.progressed
        assert search_reason(site) == reasons.CHUNKS_NOT_BUILT
        assert reasons.kind(reasons.CHUNKS_NOT_BUILT) == "availability"  # a 503
    # Eight documents per tick: two ticks of building, then ready.
    assert states == ["building", "building", "ready"]
    assert site.backend.count_chunks(site.chunks) == 20
    assert search_reason(site) is None


def test_building_without_threads_search_says_chunks_not_built_and_worker_does_not_embed(  # noqa: E501
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.setting("vector_enabled", True)
    site.write(*(site.doc(f"d{number:02d}") for number in range(20)))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "building"
    site.write(site.doc("edited", 2))
    calls = len(site.model.calls)
    cursor = state.cursor_uid
    # Two things are wrong now: the table is not built and this host has
    # no thread count.
    monkeypatch.delenv(THREADS_ENV)
    # The search keeps its order: what the record says comes first.
    assert search_reason(site) == reasons.CHUNKS_NOT_BUILT
    # The worker asks the other question, and first: it does not embed,
    # whatever the state, and says why.
    report = site.tick()
    assert report.unavailable == reasons.EMBEDDING_UNAVAILABLE
    assert not report.progressed
    assert len(site.model.calls) == calls
    assert (state.state, state.cursor_uid) == ("building", cursor)
    assert "edited" in state.pending
    # Both are there to be shown, each under its own name.
    enabled, _ = vectorize.vector_settings(site.portal)
    assert vectorize.current_blocker(enabled) == reasons.EMBEDDING_UNAVAILABLE
    assert search_unavailable_reason(site.portal) == reasons.CHUNKS_NOT_BUILT
    # With the threads back, the worker goes on where it was.
    monkeypatch.setenv(THREADS_ENV, "2")
    for _ in range(5):
        site.tick()
    assert state.state == "ready"
    assert len(state.pending) == 0


def test_tick_does_not_embed_under_model_mismatch(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"
    # Another model is configured than the one the vectors were made with.
    site.model = _other_model(site)
    site.search_model = site.model
    _configure_other_model(site)
    site.write(site.doc("a", 2))
    calls = len(site.model.calls)
    assert search_reason(site) == reasons.MODEL_MISMATCH
    report = site.tick()
    assert report.unavailable == reasons.MODEL_MISMATCH
    assert not report.progressed
    assert len(site.model.calls) == calls
    assert dict(state.pending) == {"a": 0}
    assert site.backend.count_chunks(site.chunks) == 2


def test_explicit_rebuild_proceeds_under_model_mismatch(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None
    old = state.contract
    site.model = _other_model(site)
    site.search_model = site.model
    _configure_other_model(site)
    assert search_reason(site) == reasons.MODEL_MISMATCH
    assert site.tick().unavailable == reasons.MODEL_MISMATCH
    # The rebuild is the way out of the mismatch: it is not stopped by it.
    assert vectorize.request_rebuild(site.portal) == (True, "scheduled")
    assert search_reason(site) == reasons.CHUNKS_NOT_BUILT
    report = site.tick()
    assert report.rebuild_step == (True, "done")
    assert state.state == "building"
    assert state.contract is not None and state.contract != old
    assert state.contract.dimension == 16
    assert search_reason(site) == reasons.CHUNKS_NOT_BUILT
    assert site.tick().done == 2
    assert state.state == "ready"
    assert search_reason(site) is None


def test_too_long_query_changes_no_state(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    searching = Searching(site)
    record = IAnnotations(site.portal)[KEY]
    state = state_of(site.portal)
    assert state is not None
    site.write(site.doc("waiting", 1))

    def snapshot() -> dict[str, Any]:
        return {
            "record": {
                key: dict(value) if key in ("pending", "failed") else value
                for key, value in record.items()
            },
            "engine": (site.model.engine_state, site.search_model.engine_state),
            "preloads": (site.model.preloads, site.search_model.preloads),
            "reason": search_unavailable_reason(site.portal),
            "blocker": vectorize.current_blocker(True),
        }

    before = snapshot()
    record._p_changed = False
    long_text = " ".join(f"word{number}" for number in range(600))
    with pytest.raises(SearchUnavailable) as refused:
        searching.search(long_text, "hybrid")
    assert refused.value.reason == reasons.QUERY_TOO_LONG
    # A property of this one query: nothing about the site changed.
    assert snapshot() == before
    assert not record._p_changed
    # The next, shorter search is answered, and the worker goes on.
    assert len(searching.search("search", "vector").hits) == 3
    assert site.tick().done == 1


def test_query_too_long_is_not_in_site_level_functions(site: Site) -> None:
    # Whether a query is too long is decided where the query is embedded,
    # and nowhere a site is judged without a query.
    for function in (
        service.search_unavailable_reason,
        service.search_provider,
        availability.embed_blocker,
        availability.contract_reason,
        vectorize.current_blocker,
        vectorize.run_tick,
        vectorize.tick,
        vectorize.request_rebuild,
    ):
        source = inspect.getsource(function)
        assert "QUERY_TOO_LONG" not in source, function.__name__
        assert "query_too_long" not in source, function.__name__
    assert "QUERY_TOO_LONG" in inspect.getsource(service.rank_candidates)
    # And no state of a site makes the site-level answer say it.
    site.setting("vector_enabled", True)
    answers = {search_unavailable_reason(site.portal, load=True)}
    site.write(site.doc("a"))
    site.tick()
    answers.add(search_unavailable_reason(site.portal, load=True))
    assert reasons.QUERY_TOO_LONG not in answers


def _other_model(site: Site) -> Any:
    from collective.lancedb.embedding.fake import FakeEmbeddingProvider

    return FakeEmbeddingProvider(
        model_id="other/model", dimension=16, max_tokens=512, prefix_tokens=5
    )


def _configure_other_model(site: Site) -> None:
    """Make the saved model one that resolves to another contract."""
    import dataclasses

    from collective.lancedb.embedding import models

    other = dataclasses.replace(
        models.MODELS[models.DEFAULT_MODEL], model_id="other/model", dimension=16
    )
    site.monkeypatch.setattr(models, "MODELS", {**models.MODELS, "other/model": other})
    site.setting("vector_model", "other/model")
