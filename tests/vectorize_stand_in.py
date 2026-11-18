"""A stand-in for ``collective.lancedb.vector.vectorize`` (spec 09 6.3).

The worker's side of vector search calls three functions of that module:
``after_apply``, ``tick`` and ``preload_if_enabled``. Tests of the worker's
side use this stand-in, which records the calls and returns the report a
test sets, so that they check the seams and not the embedding itself.

``tests/conftest.py`` also gives a fresh one to the Plone session, for each
test, until the module has those functions, so that the rest of the tests
run the worker as usual.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from typing import Any


@dataclass(frozen=True)
class VectorizeReport:
    """The shape the real module returns (spec 09 r1.12 6.3)."""

    done: int = 0
    skipped: int = 0
    failed: Mapping[str, str] = field(default_factory=dict)
    unavailable: str | None = None
    cursor_moved: bool = False
    state_changed: bool = False
    written: Mapping[Any, int] = field(default_factory=dict)

    @property
    def progressed(self) -> bool:
        if self.unavailable is not None:
            return False
        return self.done + self.skipped > 0 or self.cursor_moved or self.state_changed


class StandIn:
    """Records the calls; ``report`` is what ``tick`` returns."""

    def __init__(self) -> None:
        self.applied: list[tuple[Any, Any, Any]] = []
        self.ticks: list[dict[str, Any]] = []
        self.preloads: list[Any] = []
        self.report = VectorizeReport()
        self.on_tick: Any = None

    def after_apply(self, site: Any, backend: Any, batch: Any, result: Any) -> None:
        self.applied.append((site, batch, result))

    def tick(self, site: Any, backend: Any, **kwargs: Any) -> VectorizeReport:
        self.ticks.append({"site": site, **kwargs})
        if self.on_tick is not None:
            self.on_tick(site, backend, **kwargs)
        return self.report

    def preload_if_enabled(self, db: Any) -> None:
        self.preloads.append(db)
