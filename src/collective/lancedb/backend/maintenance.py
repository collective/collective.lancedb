"""Table maintenance: the only module that calls lance's optimize steps.

The steps, in order (each checked with the adopted lancedb and pylance pair
in the version spike):

1. index: add the unindexed rows to the indexes as new segments;
2. merge: merge the newest segments of an index that has too many;
3. compact: rewrite small fragments, remapping the indexes at once;
4. cleanup: remove versions older than the retention.

A failed step does not stop the later ones; its error type is reported.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from typing import Literal

from collective.lancedb.backend.records import RETENTION_DEFAULT_SECONDS
from collective.lancedb.backend.records import RETENTION_MIN_SECONDS
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import MaintenanceReport
from collective.lancedb.backend.records import StepResult

__all__ = [
    "RETENTION_DEFAULT_SECONDS",
    "RETENTION_MIN_SECONDS",
    "maintain_table",
]

StepName = Literal["index", "merge", "compact", "cleanup"]


def _segments(dataset: Any) -> dict[str, int]:
    """Index name -> number of segments."""
    return {
        str(index.name): len(index.segments) for index in dataset.describe_indices()
    }


def _unindexed(dataset: Any) -> int:
    return max(
        (
            int(dataset.stats.index_stats(name)["num_unindexed_rows"])
            for name in _segments(dataset)
        ),
        default=0,
    )


class _Interrupted(Exception):
    """should_continue said no inside a step (between merge calls)."""


def _skipped(name: StepName) -> StepResult:
    return StepResult(name, ran=False, skipped=True, seconds=0.0, error=None)


def maintain_table(
    handle: Any,
    table: str,
    policy: MaintenancePolicy,
    *,
    should_continue: Callable[[], bool] | None = None,
) -> MaintenanceReport:
    """Maintain the table behind the lancedb ``handle``.

    The caller holds the process's write lock and swaps its read handle
    afterwards. ``should_continue`` is asked before every step and before
    every merge call; when it says no, the rest is skipped. A step that has
    run is one commit, so stopping leaves no half-done step.
    """

    def fresh() -> Any:
        # to_lance() opens the dataset at the handle's version; each step
        # must see the versions the previous steps made.
        handle.checkout_latest()
        return handle.to_lance()

    def may_continue() -> bool:
        return should_continue is None or bool(should_continue())

    first = fresh()
    version_before = int(first.version)
    unindexed_before = _unindexed(first)
    removed = 0

    def index() -> bool:
        dataset = fresh()
        if _unindexed(dataset) == 0:
            return False
        dataset.optimize.optimize_indices(num_indices_to_merge=0)
        return True

    def merge() -> bool:
        ran = False
        for name, count in sorted(_segments(fresh()).items()):
            if count > policy.merge_segments_above:
                if ran and not may_continue():
                    raise _Interrupted
                fresh().optimize.optimize_indices(
                    num_indices_to_merge=policy.merge_segments, index_names=[name]
                )
                ran = True
        return ran

    def compact() -> bool:
        dataset = fresh()
        if len(dataset.get_fragments()) <= policy.compact_fragments_above:
            return False
        dataset.optimize.compact_files(
            target_rows_per_fragment=policy.compact_target_rows,
            defer_index_remap=False,
        )
        return True

    def cleanup() -> bool:
        nonlocal removed
        stats = fresh().cleanup_old_versions(
            older_than=timedelta(seconds=policy.retention_seconds)
        )
        removed = int(stats.old_versions)
        return True

    plan: tuple[tuple[StepName, Callable[[], bool]], ...] = (
        ("index", index),
        ("merge", merge),
        ("compact", compact),
        ("cleanup", cleanup),
    )
    steps: list[StepResult] = []
    interrupted = False
    for name, run in plan:
        if interrupted or not may_continue():
            interrupted = True
            steps.append(_skipped(name))
            continue
        started = time.monotonic()
        try:
            ran = run()
        except _Interrupted:
            interrupted = True
            steps.append(
                StepResult(name, True, False, time.monotonic() - started, None)
            )
            continue
        except Exception as exc:
            # A failed step does not stop the later ones.
            steps.append(
                StepResult(
                    name, True, False, time.monotonic() - started, type(exc).__name__
                )
            )
            continue
        steps.append(StepResult(name, ran, False, time.monotonic() - started, None))
    last = fresh()
    return MaintenanceReport(
        table=table,
        version_before=version_before,
        version_after=int(last.version),
        unindexed_before=unindexed_before,
        unindexed_after=_unindexed(last),
        versions_removed=removed,
        steps=tuple(steps),
        interrupted=interrupted,
    )
