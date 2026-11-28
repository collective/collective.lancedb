"""The worker's tick with a real LanceDB table, where the fake backend's
behaviour could differ."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.unit.test_worker import World
from tests.unit.test_worker import put_docs
from tests.unit.test_worker import request_build
from tests.unit.test_worker import world  # noqa: F401

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.schema import documents_table_name

pytestmark = pytest.mark.lancedb


@pytest.fixture
def real(world: World) -> Iterator[EmbeddedBackend]:  # noqa: F811
    assert world.settings.uri is not None
    backend = EmbeddedBackend(world.settings.uri)
    world.backend = backend  # type: ignore[assignment]
    yield backend
    backend.close()


def test_same_uid_in_work_and_cursor_is_written_once(
    world: World,  # noqa: F811
    real: EmbeddedBackend,
) -> None:
    put_docs(world, "/a", 3)
    request_build(world, "/a")
    with world.edit() as sites:
        sites["/a"]["outbox"].add("d001", "security_update", now=0)
    worker = world.worker()
    worker.tick()  # LanceDB refuses the same uid twice in one batch
    table = documents_table_name("/a")
    states = real.row_states(table, ["d000", "d001", "d002"])
    assert set(states) == {"d000", "d001", "d002"}
    assert {uid: state.copies for uid, state in states.items()} == {
        "d000": 1,
        "d001": 1,
        "d002": 1,
    }
    assert world.read("/a")["outbox"].count_states()["pending"] == 0


def test_fragments_stay_below_the_warning_after_a_time_triggered_maintenance(
    world: World,  # noqa: F811
    real: EmbeddedBackend,
) -> None:
    # The review's case, scaled down (optimize_writes 10 instead of 150):
    # single writes below the trigger, maintenance by time with fewer
    # fragments than the old compaction threshold (20), then single writes
    # just short of the trigger again. The status page warns above
    # optimize_writes fragments; maintenance that works must not leave
    # more. Under the old rule (compact above 20 only) the 9 fragments
    # would stay and 9 more make 18, above the warning.
    from collective.lancedb.indexing.upkeep import UpkeepSchedule
    from collective.lancedb.indexing.upkeep import UpkeepSettings

    writes = 10
    upkeep = UpkeepSchedule(
        UpkeepSettings(
            optimize_rows=1000, optimize_max_age=3600, optimize_writes=writes
        )
    )
    worker = world.worker(upkeep=upkeep)
    table = documents_table_name("/a")
    for number in range(writes - 1):
        world.save("/a", f"u{number:03d}")
        worker.tick()
    assert real.fragment_count(table) == writes - 1  # not maintained yet
    world.clock.now += 3601  # the hourly trigger
    worker.tick()
    for number in range(writes - 1, 2 * (writes - 1)):
        world.save("/a", f"u{number:03d}")
        worker.tick()
    assert real.fragment_count(table) <= writes
