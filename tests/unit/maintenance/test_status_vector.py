"""The vector item of the status page."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from collective.lancedb.embedding import provider
from collective.lancedb.embedding.contract import contract_of
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import spec_of
from collective.lancedb.maintenance import status
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import ensure_record

VECTOR_WARNINGS = {
    "vector_not_installed",
    "embedding_threads_not_set",
    "model_mismatch",
    "embedding_unavailable",
    "model_cache_not_set",
    "vectorize_failed",
    "vector_missed",
    "vector_backlog_stalled",
    "vector_index_due",
}


class Engine:
    """A provider that must never be loaded by the status page."""

    def __init__(self, state: str = "not_loaded", revision: str | None = None):
        self._state = state
        self._revision = revision

    def state(self) -> str:
        return self._state

    def revision(self) -> str | None:
        return self._revision

    def failure(self) -> str | None:
        return "OSError: no model file" if self._state == "failed" else None

    def preload(self) -> None:
        raise AssertionError("the status page loaded the model")

    def start_preload(self) -> bool:
        raise AssertionError("the status page loaded the model")


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What this process has: settings of the site, the library, the
    environment, the engine."""
    found: dict[str, Any] = {
        "enabled": False,
        "model": DEFAULT_MODEL,
        "installed": True,
        "env": {},
        "engine": Engine(),
    }
    monkeypatch.setattr(
        vectorize, "vector_settings", lambda site: (found["enabled"], found["model"])
    )
    monkeypatch.setattr(provider, "fastembed_available", lambda: found["installed"])
    # current_blocker reads the same answer through its own import.
    monkeypatch.setattr(vectorize, "fastembed_available", lambda: found["installed"])
    monkeypatch.setattr(vectorize.os, "environ", found["env"])
    monkeypatch.setattr(status.os, "environ", found["env"])

    def shared(model_id: str, *, allow_download: bool) -> Any:
        assert allow_download is False
        if provider.embedding_threads(found["env"]) is None:
            raise provider.EmbeddingUnavailable("embedding_unavailable", "no threads")
        return found["engine"]

    monkeypatch.setattr(provider, "shared_provider", shared)
    return found


def collect(site: Any) -> status._Collector:
    collector = status._Collector(site, 0.0)
    status._vector_items(collector)
    return collector


def vector_warnings(collector: status._Collector) -> set[str]:
    return set(collector.warnings) & VECTOR_WARNINGS


def test_vector_warnings_are_status_warnings() -> None:
    assert VECTOR_WARNINGS <= status.WARNINGS


def test_keyword_only_site_shows_the_item_without_warnings(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["enabled"] is False
    assert shown["installed"] is True
    assert shown["state"] == "absent"
    assert shown["embed_blocker"] == "vector_disabled"
    assert shown["model_id"] == DEFAULT_MODEL
    assert vector_warnings(collector) == set()


def test_site_without_record_says_so(site: Any, host: dict[str, Any]) -> None:
    shown = collect(site).values["vector"]
    assert shown["record"] is False
    assert shown["state"] is None


def test_enabled_without_threads_and_cache_warns(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    host["enabled"] = True
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["threads"] is None
    assert shown["embed_blocker"] == "embedding_unavailable"
    assert shown["model_cache_set"] is False
    assert shown["engine_state"] is None
    assert vector_warnings(collector) == {
        "embedding_threads_not_set",
        "model_cache_not_set",
    }


def test_enabled_without_the_extra_warns_not_installed(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    host.update(enabled=True, installed=False)
    host["env"].update(
        COLLECTIVE_LANCEDB_EMBEDDING_THREADS="2", FASTEMBED_CACHE_PATH="/models"
    )
    collector = collect(site)
    assert collector.values["vector"]["embed_blocker"] == "vector_not_installed"
    assert vector_warnings(collector) == {"vector_not_installed"}


def test_ready_host_shows_engine_and_no_warning(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    host["enabled"] = True
    host["env"].update(
        COLLECTIVE_LANCEDB_EMBEDDING_THREADS="2", FASTEMBED_CACHE_PATH="/models"
    )
    host["engine"] = Engine("loaded", "abc123")
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["threads"] == 2
    assert shown["embed_blocker"] is None
    assert shown["engine_state"] == "loaded"
    assert shown["model_revision"] == "abc123"
    assert shown["model_cache_set"] is True
    assert vector_warnings(collector) == set()


def test_engine_that_failed_to_load_warns(site: Any, host: dict[str, Any]) -> None:
    ensure_record(site)
    host["enabled"] = True
    host["env"].update(
        COLLECTIVE_LANCEDB_EMBEDDING_THREADS="2", FASTEMBED_CACHE_PATH="/models"
    )
    host["engine"] = Engine("failed")
    collector = collect(site)
    assert collector.values["vector"]["engine_failure"] == "OSError: no model file"
    assert vector_warnings(collector) == {"embedding_unavailable"}


def test_counts_and_flags_of_the_record(site: Any, host: dict[str, Any]) -> None:
    record = ensure_record(site)
    record.start_building(contract_of(spec_of(DEFAULT_MODEL)), epoch=None)
    record.add_pending("uid-secret-1")
    record.add_pending("uid-secret-2")
    record.failed["uid-secret-3"] = "embedding_failed"
    record.cursor_uid = "uid-secret-4"
    record.missed = True
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["state"] == "building"
    assert shown["pending"] == 2
    assert shown["failed"] == 1
    assert shown["cursor"] is True
    assert shown["scanning"] is True
    assert shown["missed"] is True
    assert shown["contract_check"] is None
    assert {"vectorize_failed", "vector_missed"} <= vector_warnings(collector)
    # Documents wait while vector search is off: the backlog is stalled.
    assert shown["backlog_stalled"] is True
    assert "vector_backlog_stalled" in collector.warnings
    # Counts only: no uid reaches the page.
    assert "uid-secret" not in json.dumps(status.plain(collector.values))


def test_other_model_in_the_table_is_a_mismatch(
    site: Any, host: dict[str, Any]
) -> None:
    record = ensure_record(site)
    other = replace(contract_of(spec_of(DEFAULT_MODEL)), dimension=768)
    record.start_building(other, epoch=None)
    host["enabled"] = True
    collector = collect(site)
    assert collector.values["vector"]["contract_check"] == "model_mismatch"
    assert collector.values["vector"]["contract"]["dimension"] == 768
    assert "model_mismatch" in collector.warnings


def test_chunk_rows_without_a_database_are_unreadable(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    collector = collect(site)
    # No ZODB connection here: the count is unreadable, the rest is shown.
    assert "vector.chunks" in collector.unreadable
    assert collector.values["vector"]["chunks"] is None


def test_search_reason_is_what_a_search_would_answer(
    site: Any, host: dict[str, Any]
) -> None:
    ensure_record(site)
    assert collect(site).values["vector"]["search_reason"] == "vector_disabled"
    host["enabled"] = True
    host["env"].update(
        COLLECTIVE_LANCEDB_EMBEDDING_THREADS="2", FASTEMBED_CACHE_PATH="/models"
    )
    # Never turned on yet: nothing is embedded.
    assert collect(site).values["vector"]["search_reason"] == "chunks_not_built"


def test_search_reason_never_loads_the_model(
    site: Any, host: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.vector import service

    seen: list[Any] = []
    real = service.search_unavailable_reason

    def spy(site: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(site, **kwargs)

    monkeypatch.setattr(service, "search_unavailable_reason", spy)
    ensure_record(site)
    collect(site)
    assert seen and all(not kwargs.get("load") for kwargs in seen)


@pytest.mark.usefixtures("site_search_counts")
@pytest.mark.parametrize("installed", [True, False])
def test_counts_of_the_search_pages_ranking_are_shown(
    site: Any, host: dict[str, Any], installed: bool
) -> None:
    from collective.lancedb.vector import service

    ensure_record(site)
    host["installed"] = installed
    collector = collect(site)
    shown = collector.values["vector"]
    # Before any search: nothing counted, and the items can be read.
    assert shown["site_search_answered"] == 0
    assert shown["site_search_fallbacks"] == {}
    assert not any("site_search" in key for key in collector.unreadable)
    service.count_site_search(None)
    service.count_site_search("vector_not_installed")
    service.count_site_search("vector_not_installed")
    shown = collect(site).values["vector"]
    assert shown["site_search_answered"] == 1
    assert shown["site_search_fallbacks"] == {"vector_not_installed": 2}
    assert not any("site_search" in w for w in collect(site).warnings)


@pytest.fixture
def no_cache_uses() -> Any:
    from collective.lancedb.vector.cache import forget_cache_uses

    forget_cache_uses()
    yield
    forget_cache_uses()


@pytest.mark.usefixtures("no_cache_uses")
def test_the_cache_is_shown_once_the_writer_looked_for_it(
    site: Any, host: dict[str, Any]
) -> None:
    from collective.lancedb import config
    from collective.lancedb.vector.cache import cache_use

    ensure_record(site)
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.backend.shared import use_backend

    writer = replace(config.current_settings(), role=config.Role.WRITER)
    with config.use_settings(writer), use_backend(FakeBackend()):
        shown = collect(site).values["vector"]["cache"]
        # The worker has not looked yet.
        assert shown["state"] is None
        from collective.lancedb.backend.shared import peek_backend

        backend = peek_backend()
        assert backend is not None
        use = cache_use(backend, spec_of(DEFAULT_MODEL))
        use.state, use.rows, use.used = "active", 7, 3
        shown = collect(site).values["vector"]["cache"]
    assert (shown["state"], shown["rows"], shown["used"]) == ("active", 7, 3)
    # A path is never shown.
    assert not any("/" in str(value) for value in shown.values())


@pytest.mark.usefixtures("no_cache_uses")
@pytest.mark.parametrize("role", ["reader", "none"])
def test_a_process_that_does_not_embed_ignores_the_cache(
    site: Any, host: dict[str, Any], role: str
) -> None:
    from collective.lancedb import config

    ensure_record(site)
    settings = replace(config.current_settings(), role=config.Role(role))
    with config.use_settings(settings):
        shown = collect(site).values["vector"]["cache"]
    assert shown["state"] == "ignored"


# -- the approximate index of the vectors ---------------------------------------------


@pytest.fixture
def chunks(monkeypatch: pytest.MonkeyPatch, site: Any) -> Any:
    """A fake backend with the site's chunks table of three rows; the
    threshold of the index is two rows."""
    from collective.lancedb.backend import shared
    from collective.lancedb.backend import vector_index
    from collective.lancedb.backend.fake import FakeBackend
    from collective.lancedb.backend.schema import chunks_table_name
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.site import site_id_of

    backend = FakeBackend()
    table = chunks_table_name(site_id_of(site))
    backend.ensure_table(documents_table_name(site_id_of(site)))
    backend.ensure_chunks_table(table, 2)
    # Only counted here.
    backend._tables[table].rows.extend({"uid": "u", "chunk_index": n} for n in range(3))
    monkeypatch.setattr(shared, "get_backend", lambda root: backend)
    monkeypatch.setattr(vector_index, "MIN_ROWS", 2)
    site._p_jar = type("Jar", (), {"root": lambda self: {}})()
    return backend, table


def ready_record(site: Any) -> Any:
    record = ensure_record(site)
    record.start_building(contract_of(spec_of(DEFAULT_MODEL)), epoch=None)
    record.finish_building()
    return record


def test_an_index_is_due_on_a_ready_table_of_enough_rows(
    site: Any, host: dict[str, Any], chunks: Any
) -> None:
    backend, table = chunks
    ready_record(site)
    collector = collect(site)
    shown = collector.values["vector"]
    assert (shown["chunks"], shown["index"], shown["index_due"]) == (3, None, True)
    assert "vector_index_due" in collector.warnings
    # Made: shown as the table reports it, and no longer due.
    backend.build_vector_index(table)
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["index_due"] is False
    assert "vector_index_due" not in collector.warnings
    assert shown["index"] == {
        "index_type": "IvfSq",
        "distance": "cosine",
        "segments": 1,
        "indexed_rows": 3,
        "unindexed_rows": 0,
    }


def test_an_index_being_made_is_marked_and_not_warned_about(
    site: Any, host: dict[str, Any], chunks: Any
) -> None:
    record = ready_record(site)
    assert collect(site).values["vector"]["index_building_since"] is None
    record.mark_index_building(42.0)
    collector = collect(site)
    shown = collector.values["vector"]
    assert shown["index_building_since"] == 42.0
    # Still due (no index yet), but the action is under way.
    assert shown["index_due"] is True
    assert "vector_index_due" not in collector.warnings
    record.clear_index_building()
    collector = collect(site)
    assert collector.values["vector"]["index_building_since"] is None
    assert "vector_index_due" in collector.warnings


def test_no_index_is_due_while_the_vectors_are_built(
    site: Any, host: dict[str, Any], chunks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend import vector_index

    record = ensure_record(site)
    record.start_building(contract_of(spec_of(DEFAULT_MODEL)), epoch=None)
    collector = collect(site)
    assert collector.values["vector"]["index_due"] is False
    assert "vector_index_due" not in collector.warnings
    record.finish_building()
    monkeypatch.setattr(vector_index, "MIN_ROWS", 4)
    assert collect(site).values["vector"]["index_due"] is False


def test_an_unreadable_index_is_said_and_the_count_still_shown(
    site: Any, host: dict[str, Any], chunks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.backend.vector_index import VectorIndexUnreadable

    backend, _ = chunks
    ready_record(site)

    def unreadable(table: Any) -> Any:
        raise VectorIndexUnreadable("no list")

    monkeypatch.setattr(backend, "vector_index_state", unreadable)
    collector = collect(site)
    assert collector.unreadable == ["vector.index"]
    assert collector.values["vector"]["chunks"] == 3
    assert collector.values["vector"]["index_due"] is False


def test_documents_cut_now_are_counted_without_their_uids(
    site: Any, host: dict[str, Any]
) -> None:
    record = ready_record(site)
    record.embedded("uid-secret-cut", truncated=True, body_version=1)
    record.embedded("uid-secret-whole", truncated=False, body_version=1)
    collector = collect(site)
    assert collector.values["vector"]["truncated_docs"] == 1
    assert "uid-secret" not in json.dumps(status.plain(collector.values))


def test_an_old_record_shows_the_count_as_not_known(
    site: Any, host: dict[str, Any]
) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.vector.state import KEY
    from collective.lancedb.vector.state import TRUNCATED

    ready_record(site)
    stored = IAnnotations(site)[KEY]
    del stored[TRUNCATED]
    # The running total of the version before: not the number cut now.
    stored["truncated_docs"] = 5
    assert collect(site).values["vector"]["truncated_docs"] is None
