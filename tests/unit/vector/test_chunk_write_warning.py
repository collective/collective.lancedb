"""A failed write to the chunks table beside a keyword write is logged.

The failure is counted and a comparison of all chunks is asked for; the
log line is what an operator reading the logs sees of it. It names the
type of the error only: a message may carry paths or text.
"""

from __future__ import annotations

import logging

import pytest
from ZODB.POSException import ConflictError

from .conftest import World

LOGGER = "collective.lancedb.vector.vectorize"
#: Stands for what an error message may carry.
SECRET = "/srv/private/path and body text"


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.WARNING
    ]


def broken(error: BaseException) -> object:
    def fail(*args: object, **kw: object) -> int:
        raise error

    return fail


def test_a_failed_removal_logs_one_warning_with_the_type_only(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    monkeypatch.setattr(world.backend, "delete_chunks", broken(RuntimeError(SECRET)))
    caplog.set_level(logging.INFO, logger=LOGGER)
    world.write(world.gone("a", 2))
    assert world.state.after_apply_failures == 1
    assert warnings(caplog) == [
        "vectors could not be removed after a keyword write (RuntimeError); "
        "every document is compared with its vectors again"
    ]
    assert SECRET not in caplog.text


def test_a_failed_permission_update_logs_one_warning_with_the_type_only(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ready(world.doc("a"))
    monkeypatch.setattr(world.backend, "update_chunk_filters", broken(OSError(SECRET)))
    caplog.set_level(logging.INFO, logger=LOGGER)
    world.write(world.acl("a", 2, "Member"))
    assert world.state.after_apply_failures == 1
    assert warnings(caplog) == [
        "permissions of vectors could not be updated after a keyword write "
        "(OSError); every document is compared with its vectors again"
    ]
    assert SECRET not in caplog.text


def test_writes_that_succeed_log_no_warning(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.ready(world.doc("a"), world.doc("b"))
    caplog.set_level(logging.INFO, logger=LOGGER)
    world.write(world.gone("a", 2), world.acl("b", 2, "Member"))
    assert world.state.after_apply_failures == 0
    assert warnings(caplog) == []


@pytest.mark.parametrize("method", ["delete_chunks", "update_chunk_filters"])
def test_a_conflict_error_is_raised_and_not_logged(
    world: World,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    world.ready(world.doc("a"))
    monkeypatch.setattr(world.backend, method, broken(ConflictError()))
    caplog.set_level(logging.INFO, logger=LOGGER)
    item = world.gone("a", 2) if method == "delete_chunks" else world.acl("a", 2, "M")
    with pytest.raises(ConflictError):
        world.write(item)
    assert world.state.after_apply_failures == 0
    assert warnings(caplog) == []
