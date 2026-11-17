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
