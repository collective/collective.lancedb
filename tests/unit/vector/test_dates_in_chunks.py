"""The chunks carry the created and modified dates of their document; the
older chunks tables get them in place, and the writer says once, for each
site, when its chunks table is complete."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.schema import chunks_schema_before_dates
from collective.lancedb.backend.schema import chunks_schema_without_key

from .both import world  # noqa: F401
from .conftest import DIMENSION
from .conftest import World
from .test_key_column_tick import keyed
from .test_key_column_tick import make_table
from .test_key_column_tick import new_process
from .test_key_column_tick import shape
from .test_reuse_vectors import rows
from .test_reuse_vectors import words

CREATED = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
MODIFIED = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)
LOGGER = "collective.lancedb.vector.vectorize"
COMPLETE = "the chunks table has the key and date columns"


def dated(world: World, uid: str, generation: int = 1, **kw: Any) -> Any:  # noqa: F811
    return replace(world.doc(uid, generation, **kw), created=CREATED, modified=MODIFIED)


def aware(value: Any) -> Any:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def test_chunks_carry_the_dates_of_their_document(world: World) -> None:  # noqa: F811
    keyed(world).ready(dated(world, "a", body=words("a", 2)), world.doc("b"))
    assert {(aware(r["created"]), aware(r["modified"])) for r in rows(world, "a")} == {
        (CREATED, MODIFIED)
    }
    assert {(r["created"], r["modified"]) for r in rows(world, "b")} == {(None, None)}


def test_an_edit_that_only_changes_the_dates_uses_the_vectors_again(
    world: World,  # noqa: F811
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    world.write(dated(world, "a", 2, body=body))
    assert world.tick().reused == 2
    assert world.embedded_texts() == []
    assert {aware(r["modified"]) for r in rows(world, "a")} == {MODIFIED}


@pytest.mark.parametrize(
    "older", [chunks_schema_without_key, chunks_schema_before_dates]
)
def test_both_older_chunks_tables_get_the_dates(world: World, older: Any) -> None:  # noqa: F811
    make_table(world, older(DIMENSION))
    keyed(world).ready(dated(world, "a", body=words("a", 2)))
    assert shape(world) == "current"
    assert {aware(r["created"]) for r in rows(world, "a")} == {CREATED}


# -- the line that says the table is complete --------------------------------------


def complete_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if COMPLETE in r.getMessage()]


def test_a_new_table_is_said_complete_once_it_is_there(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    keyed(world)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        world.write(world.doc("a", body=words("a", 2)), tell=False)
        first = world.tick()
        # Not before the table is made: the first tick makes it.
        assert first.state_changed
        world.run()
        world.write(world.doc("a", 2, body=words("a", 2)))
        world.run()
    lines = complete_lines(caplog)
    assert len(lines) == 1
    assert "/site" in lines[0]
    assert "fake-revision-1" in lines[0]


def test_an_older_table_brought_up_to_date_is_said_complete(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_table(world, chunks_schema_before_dates(DIMENSION))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        keyed(world).ready(world.doc("a", body=words("a", 2)))
    assert len(complete_lines(caplog)) == 1


def test_a_table_that_could_not_be_brought_up_to_date_is_not_said_complete(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_table(world, chunks_schema_before_dates(DIMENSION))

    def refuse(*args: Any, **kw: Any) -> Any:
        raise BackendError("the commit failed")

    monkeypatch.setattr(world.backend, "add_chunk_columns", refuse)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        keyed(world).ready(world.doc("a", body=words("a", 2)))
    assert complete_lines(caplog) == []
    assert "could not be added" in caplog.text


def test_a_lost_lease_says_nothing(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_table(world, chunks_schema_before_dates(DIMENSION))
    keyed(world).write(world.doc("a", body=words("a", 2)), tell=False)
    world.lease = False
    with caplog.at_level(logging.INFO, logger=LOGGER):
        world.tick()
    assert complete_lines(caplog) == []


def test_a_writer_that_cannot_embed_says_nothing(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    keyed(world).ready(world.doc("a", body=words("a", 2)))
    new_process(world)
    world.blocker = "embedding_unavailable"
    with caplog.at_level(logging.INFO, logger=LOGGER):
        world.write(world.doc("a", 2, body=words("a", 2)))
        world.tick()
    assert complete_lines(caplog) == []


def test_without_a_revision_the_line_says_no_keys_are_made(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    world.model.model_revision = None
    with caplog.at_level(logging.INFO, logger=LOGGER):
        keyed(world).ready(world.doc("a", body=words("a", 2)))
    (line,) = complete_lines(caplog)
    assert "no keys" in line


def test_a_missing_table_is_not_said_complete(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    keyed(world).ready(world.doc("a", body=words("a", 2)))
    # The table is gone while the record says ready: nothing makes it here.
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        backend.drop_table(world.chunks)
    else:
        del backend._tables[world.chunks]
    new_process(world)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        world.write(world.doc("a", 2, body=words("a", 3)))
        # The write of the chunks fails: no table.
        with contextlib.suppress(Exception):
            world.tick()
    assert complete_lines(caplog) == []
