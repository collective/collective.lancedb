"""A site's steps after the tick see what the tick committed.

The tick takes the administrator's requests and completes the queue's
jobs in its own transaction; the session's own work after it
(``after_commit``) runs in another one, and only once the tick committed:
another connection already sees the jobs done, and a request taken in the
tick is not in the record any more.
"""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker import World
from tests.unit.test_worker import world  # noqa: F401


def test_after_commit_sees_the_tick_committed(world: World) -> None:  # noqa: F811
    worker = world.worker()
    seen: list[tuple[int, tuple[str, ...], frozenset[str]]] = []

    def after(session: Any, backend: Any, state: Any, **kwargs: Any) -> bool:
        if session.site_id == "/a":
            committed = world.read("/a")
            seen.append(
                (
                    committed["outbox"].stats().pending,
                    tuple(committed.get("requests", ())),
                    kwargs["requested"],
                )
            )
        return False

    world.sites.after = after
    world.save("/a", "u1")
    with world.edit() as sites:
        sites["/a"]["requests"] = ("drop_unused",)
    worker.tick()
    # The job is done and the request taken for every other connection;
    # the request was handed over from the tick, not read again.
    assert seen == [(0, (), frozenset({"drop_unused"}))]
