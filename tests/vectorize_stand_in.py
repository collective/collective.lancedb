"""A stand-in for ``collective.lancedb.vector.vectorize``.

The worker's side of vector search calls these functions of that module:
``after_apply``, ``mark_missed``, ``tick``, ``preload_if_enabled`` and
``request_rebuild``.
Tests of the worker's side use this stand-in, which records the calls and
returns the report (the real ``VectorizeReport``) a test sets, so that they
check the seams and not the embedding itself.

The rest of the tests run the real module
(``tests/quality/test_vectorize_seams.py`` checks that).
"""

from __future__ import annotations

from typing import Any

from collective.lancedb.vector.vectorize import VectorizeReport

#: A tick that did nothing.
NOTHING = VectorizeReport(done=0, skipped=0, failed={}, unavailable=None)


class StandIn:
    """Records the calls; ``report`` is what ``tick`` returns."""

    def __init__(self) -> None:
        self.applied: list[tuple[Any, Any, Any]] = []
        self.ticks: list[dict[str, Any]] = []
        self.preloads: list[Any] = []
        #: ``reader`` of each preload: a reader loads without downloading.
        self.preload_readers: list[bool] = []
        self.report = NOTHING
        self.rebuilds: list[Any] = []
        self.apply_error: BaseException | None = None
        #: What after_apply returns: chunk rows written per table.
        self.apply_written: Any = None
        self.missed: list[tuple[Any, Any]] = []
        self.missed_batches: list[tuple[Any, Any]] = []
        self.rebuild_answer: tuple[bool, str] = (True, "scheduled")
        self.on_tick: Any = None
        self.rescans: list[Any] = []
        self.index_builds: list[Any] = []
        self.index_answer = "created"
        #: ("mark", site) and ("clear", site), in order.
        self.index_marks: list[tuple[str, Any]] = []
        #: When a list, the calls of the steps are appended in order.
        self.order: list[str] | None = None

    def after_apply(self, site: Any, backend: Any, batch: Any, result: Any) -> Any:
        self.applied.append((site, batch, result))
        if self.apply_error is not None:
            raise self.apply_error
        return self.apply_written

    def mark_missed(
        self,
        site: Any,
        error: BaseException | str,
        batch: Any = None,
        result: Any = None,
    ) -> None:
        self.missed.append((site, error))
        self.missed_batches.append((batch, result))

    def tick(self, site: Any, backend: Any, **kwargs: Any) -> VectorizeReport:
        self.ticks.append({"site": site, **kwargs})
        if self.order is not None:
            self.order.append("tick")
        if self.on_tick is not None:
            self.on_tick(site, backend, **kwargs)
        return self.report

    def preload_if_enabled(self, db: Any, *, reader: bool = False) -> int:
        self.preloads.append(db)
        self.preload_readers.append(reader)
        return 0

    def request_rescan(self, site: Any) -> bool:
        self.rescans.append(site)
        return True

    def build_vector_index(
        self, site: Any, backend: Any, *, lease_ok: Any, keepalive: Any
    ) -> str:
        self.index_builds.append(site)
        if self.order is not None:
            self.order.append("build_vector_index")
        # As the real module: the rebuild asked for first holds it back.
        return "skipped_rebuilding" if self.rebuilds else self.index_answer

    def mark_index_building(self, site: Any, *, now: float) -> None:
        self.index_marks.append(("mark", site))
        if self.order is not None:
            self.order.append("mark_index_building")

    def clear_index_building(self, site: Any) -> None:
        self.index_marks.append(("clear", site))
        if self.order is not None:
            self.order.append("clear_index_building")

    def request_rebuild(self, site: Any) -> tuple[bool, str]:
        self.rebuilds.append(site)
        if self.order is not None:
            self.order.append("request_rebuild")
        return self.rebuild_answer
