"""Whether a site can answer a vector or hybrid search now, and why not."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from collective.lancedb import reasons
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.vector.service import search_unavailable_reason
from collective.lancedb.vector.state import state_of

from .conftest import Site

pytestmark = pytest.mark.plone


def ready(site: Site) -> Site:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"
    site.asked.clear()
    return site


def test_ready_site_can_answer(site: Site) -> None:
    ready(site)
    assert search_unavailable_reason(site.portal, load=True) is None
    # The search's provider never downloads.
    assert site.asked == [(DEFAULT_MODEL, False)]


def test_reasons_are_checked_in_table_order(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Everything is wrong at once; one thing after the other is put right.
    monkeypatch.delenv(THREADS_ENV)
    site.search_model.engine_state = "not_loaded"
    site.search_model.load_error = EmbeddingUnavailable(
        reasons.EMBEDDING_UNAVAILABLE, "no model files"
    )
    site.installed = False
    portal = site.portal
    assert search_unavailable_reason(portal, load=True) == reasons.VECTOR_NOT_INSTALLED
    site.installed = True
    assert search_unavailable_reason(portal, load=True) == reasons.VECTOR_DISABLED
    site.setting("vector_enabled", True)
    # Not built: known from the record alone, before anything is loaded.
    assert search_unavailable_reason(portal, load=True) == reasons.CHUNKS_NOT_BUILT
    state = state_of(portal)
    assert state is not None
    current = dataclasses.replace(_contract(), model_id="another/model")
    state.start_building(current, epoch=None)
    assert search_unavailable_reason(portal, load=True) == reasons.CHUNKS_NOT_BUILT
    state.finish_building()
    assert search_unavailable_reason(portal, load=True) == reasons.MODEL_MISMATCH
    state.start_building(_contract(), epoch=None)
    state.finish_building()
    # Only now the host's own shortcomings: no thread count ...
    assert search_unavailable_reason(portal, load=True) == reasons.EMBEDDING_UNAVAILABLE
    assert site.asked == []
    monkeypatch.setenv(THREADS_ENV, "2")
    # ... and a model that cannot be loaded.
    assert search_unavailable_reason(portal, load=True) == reasons.EMBEDDING_UNAVAILABLE
    assert site.asked == [(DEFAULT_MODEL, False)]
    site.search_model.load_error = None
    assert search_unavailable_reason(portal, load=True) is None
    assert site.search_model.engine_state == "loaded"


def _contract() -> Any:
    from collective.lancedb.embedding.contract import contract_of
    from collective.lancedb.embedding.models import spec_of

    return contract_of(spec_of(DEFAULT_MODEL))


def test_building_site_does_not_answer(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"))
    site.lease = False
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "building"
    # A table that is only partly embedded gives no answer.
    assert search_unavailable_reason(site.portal, load=True) == reasons.CHUNKS_NOT_BUILT


def test_site_without_record_does_not_answer(
    integration: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = Site(integration["portal"], monkeypatch, record=False)
    assert search_unavailable_reason(bare.portal, load=True) == reasons.VECTOR_DISABLED
    bare.setting("vector_enabled", True)
    assert search_unavailable_reason(bare.portal, load=True) == reasons.CHUNKS_NOT_BUILT
    assert state_of(bare.portal) is None


def test_unknown_model_does_not_answer(site: Site) -> None:
    ready(site)
    site.setting("vector_model", "no/such-model")
    # The stored vectors are of another model than the one configured.
    assert search_unavailable_reason(site.portal, load=True) == reasons.MODEL_MISMATCH
    assert site.asked == []


def test_asking_changes_nothing(site: Site) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.vector.state import KEY

    ready(site)
    record = IAnnotations(site.portal)[KEY]
    record._p_changed = False
    for wrong in (False, True):
        site.installed = wrong
        search_unavailable_reason(site.portal, load=True)
    assert not record._p_changed
    # A model that is loading elsewhere is not waited for, and not preloaded
    # in the background from a request.
    site.installed = True
    site.search_model.engine_state = "not_loaded"
    site.search_model.load_error = EmbeddingUnavailable(
        reasons.EMBEDDING_UNAVAILABLE, "the model is being loaded"
    )
    assert (
        search_unavailable_reason(site.portal, load=True)
        == reasons.EMBEDDING_UNAVAILABLE
    )
    assert site.search_model.preloads == 0


def test_bad_thread_setting_is_embedding_unavailable(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(site)
    monkeypatch.setenv(THREADS_ENV, "many")
    assert (
        search_unavailable_reason(site.portal, load=True)
        == reasons.EMBEDDING_UNAVAILABLE
    )


# -- asking without loading the model (the status page) --------------------------------


def test_default_does_not_load_the_model(site: Site) -> None:
    ready(site)
    site.search_model.engine_state = "not_loaded"
    loads: list[int] = []
    site.search_model.preload = lambda: loads.append(1)  # type: ignore[method-assign]
    # Reading the model from disk can take long: a page that only shows
    # the state does not start it.
    assert search_unavailable_reason(site.portal) == reasons.EMBEDDING_UNAVAILABLE
    assert search_unavailable_reason(site.portal, load=False) == (
        reasons.EMBEDDING_UNAVAILABLE
    )
    assert loads == []
    assert site.search_model.preloads == 0
    assert site.search_model.engine_state == "not_loaded"
    # A search loads it, and from then on the page sees it loaded.
    del site.search_model.preload
    assert search_unavailable_reason(site.portal, load=True) is None
    assert search_unavailable_reason(site.portal) is None


def test_reasons_without_loading_follow_the_same_order(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    loads: list[int] = []
    site.search_model.preload = lambda: loads.append(1)  # type: ignore[method-assign]
    site.search_model.engine_state = "not_loaded"
    monkeypatch.delenv(THREADS_ENV)
    site.installed = False
    portal = site.portal
    assert search_unavailable_reason(portal) == reasons.VECTOR_NOT_INSTALLED
    site.installed = True
    assert search_unavailable_reason(portal) == reasons.VECTOR_DISABLED
    site.setting("vector_enabled", True)
    assert search_unavailable_reason(portal) == reasons.CHUNKS_NOT_BUILT
    state = state_of(portal)
    assert state is not None
    state.start_building(
        dataclasses.replace(_contract(), model_id="another/model"), epoch=None
    )
    state.finish_building()
    assert search_unavailable_reason(portal) == reasons.MODEL_MISMATCH
    state.start_building(_contract(), epoch=None)
    state.finish_building()
    # No thread count: no provider is even asked for.
    assert search_unavailable_reason(portal) == reasons.EMBEDDING_UNAVAILABLE
    assert site.asked == []
    monkeypatch.setenv(THREADS_ENV, "2")
    # A model that is not loaded: the last reason, and still no load.
    assert search_unavailable_reason(portal) == reasons.EMBEDDING_UNAVAILABLE
    assert site.asked == [(DEFAULT_MODEL, False)]
    assert loads == []
    site.search_model.engine_state = "loaded"
    assert search_unavailable_reason(portal) is None
    assert loads == []


def test_search_provider_does_not_load_unless_told(site: Site) -> None:
    from collective.lancedb.vector.service import search_provider

    ready(site)
    site.search_model.engine_state = "not_loaded"
    assert search_provider(site.portal) == (reasons.EMBEDDING_UNAVAILABLE, None)
    assert site.search_model.engine_state == "not_loaded"
    assert search_provider(site.portal, load=True) == (None, site.search_model)
