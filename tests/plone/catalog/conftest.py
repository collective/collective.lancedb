"""Fixtures for the catalog tests: a role, a fake backend behind the
search entrance, and the build marker."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from tempfile import gettempdir
from typing import Any

import pytest

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog import gate
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.config import use_settings
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of


@dataclass
class Freshness:
    state: str = "fresh"


@dataclass
class Handle:
    backend: Any
    table: Any
    site_id: str
    freshness: Freshness = field(default_factory=Freshness)


@dataclass
class Entrance:
    """Stands for ``site.open_for_search``: records the sites it was asked
    for and hands out a handle on a fake backend."""

    backend: FakeBackend
    calls: list[Any] = field(default_factory=list)
    freshness: str = "fresh"
    error: Exception | None = None

    def __call__(self, site: Any) -> Handle:
        self.calls.append(site)
        if self.error is not None:
            raise self.error
        return Handle(
            self.backend,
            active_table(site),
            site_id_of(site),
            Freshness(self.freshness),
        )


def role(kind: Role) -> Any:
    return use_settings(Settings(role=kind, uri=None, client_home=Path(gettempdir())))


@pytest.fixture
def search_role() -> Iterator[None]:
    """Searches need a writer or a reader; the layer's default is none."""
    with role(Role.WRITER):
        yield


@pytest.fixture
def entrance(monkeypatch: pytest.MonkeyPatch) -> Entrance:
    found = Entrance(FakeBackend())
    monkeypatch.setattr(gate, "_open_for_search", found)
    return found


def set_marker(site: Any, state: str, *, table_created: bool = False) -> None:
    build_store.save(site, Marker(state, table_created=table_created))
