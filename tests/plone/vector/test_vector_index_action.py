"""The action that makes the approximate index of the vectors: when the
worker makes it, and what it records otherwise."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from collective.lancedb.backend import vector_index
from collective.lancedb.vector import vectorize
from collective.lancedb.vector.state import state_of

from .conftest import Site

pytestmark = pytest.mark.plone


class Keep:
    def may_continue(self) -> bool:
        return True


class Calls:
    def __init__(self, site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
        self.kept: list[str] = []
        self.built: list[Any] = []
        original = site.backend.build_vector_index

        def build(table: Any) -> str:
            # Made while the lease is kept alive.
            self.built.append((table, list(self.kept)))
            return original(table)

        monkeypatch.setattr(site.backend, "build_vector_index", build)

    @contextmanager
    def keepalive(self) -> Any:
        self.kept.append("in")
        try:
            yield Keep()
        finally:
            self.kept.remove("in")


@pytest.fixture
def calls(site: Site, monkeypatch: pytest.MonkeyPatch) -> Calls:
    monkeypatch.setattr(vector_index, "MIN_ROWS", 2)
    return Calls(site, monkeypatch)


def ready(site: Site) -> None:
    site.setting("vector_enabled", True)
    site.write(site.doc("a"), site.doc("b"), site.doc("c"))
    site.tick()
    state = state_of(site.portal)
    assert state is not None and state.state == "ready"


def build(site: Site, calls: Calls, *, lease: bool = True) -> str:
    return vectorize.build_vector_index(
        site.portal, site.backend, lease_ok=lambda: lease, keepalive=calls.keepalive
    )


def test_the_index_is_made_while_the_lease_is_kept_alive(
    site: Site, calls: Calls
) -> None:
    ready(site)
    assert build(site, calls) == "created"
    assert calls.built == [(site.chunks, ["in"])]
    assert build(site, calls) == "retrained"


def test_below_the_threshold_nothing_is_made(
    site: Site, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(site)
    monkeypatch.setattr(vector_index, "MIN_ROWS", 100)
    assert build(site, calls) == "below_threshold"
    assert site.backend.vector_index_state(site.chunks) is None


def test_vector_search_off_or_never_on(site: Site, calls: Calls) -> None:
    # Never on: no record of chunks.
    assert build(site, calls) == "vector_off"
    ready(site)
    site.setting("vector_enabled", False)
    assert build(site, calls) == "vector_off"
    site.setting("vector_enabled", True)
    site.installed = False  # a process without the extra
    assert build(site, calls) == "vector_off"
    assert calls.built == []


def test_no_chunks_table(site: Site, calls: Calls) -> None:
    ready(site)
    site.backend.drop_table(site.chunks)
    assert build(site, calls) == "no_chunks_table"
    assert calls.built == []


def test_not_made_while_the_vectors_are_built_again(site: Site, calls: Calls) -> None:
    ready(site)
    state = state_of(site.portal)
    assert state is not None
    ok, _ = vectorize.request_rebuild(site.portal)
    assert ok and state.reset_pending
    assert build(site, calls) == "skipped_rebuilding"
    # Emptied and building: still not on old chunks.
    site.tick()
    assert state.state == "building" or state.reset_pending
    assert build(site, calls) == "skipped_rebuilding"
    assert calls.built == []


def test_not_made_while_writes_are_held(
    site: Site, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collective.lancedb.maintenance import manifest

    ready(site)
    monkeypatch.setattr(manifest, "writes_held", lambda portal: "rebuild")
    assert build(site, calls) == "skipped_rebuilding"
    assert calls.built == []


def test_made_during_a_comparison_of_the_vectors(site: Site, calls: Calls) -> None:
    # The rows are only written again: they serve for training.
    ready(site)
    state = state_of(site.portal)
    assert state is not None
    state._set_scanning(True)
    assert (state.state, state.scanning) == ("ready", True)
    assert build(site, calls) == "created"


def test_not_made_without_the_lease(site: Site, calls: Calls) -> None:
    ready(site)
    assert build(site, calls, lease=False) == "interrupted"
    assert calls.built == []
