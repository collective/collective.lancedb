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

import pyarrow as pa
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
from .test_reuse_vectors import texts_of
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


# -- a table of another shape is refused, an older one that fails goes on ---------


def drop_columns(world: World, names: list[str]) -> None:  # noqa: F811
    """Take ``names`` away from the chunks table, keeping its rows."""
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).open_table(world.chunks).drop_columns(names)
        backend.refresh(world.chunks)
    else:
        state = backend._table(world.chunks)
        state.schema = pa.schema([f for f in state.schema if f.name not in names])
        state.rows = [
            {k: v for k, v in row.items() if k not in names} for row in state.rows
        ]
    new_process(world)


def schema_of(world: World) -> Any:  # noqa: F811
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        import lancedb

        return lancedb.connect(str(backend.uri)).open_table(world.chunks).schema
    return backend._table(world.chunks).schema


def test_a_ready_table_with_one_date_only_is_refused_and_the_work_stays(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_columns(world, ["modified"])
    assert shape(world) == "other"
    before = schema_of(world)
    world.write(dated(world, "a", 2, body=body))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(2):
            # Refused every time, not only the first: nothing is remembered.
            report = world.tick()
            assert report.unavailable == "lance_unavailable"
    assert world.embedded_texts() == []
    assert world.backend.replaces == []
    assert "a" in world.state.pending
    assert world.state.state == "ready"
    assert schema_of(world) == before
    assert "a shape this version does not write" in caplog.text
    assert complete_lines(caplog) == []


def test_an_older_table_that_cannot_be_given_the_columns_is_written(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_columns(world, ["embedding_key", "created", "modified"])
    assert shape(world) == "older"

    def refuse(*args: Any, **kw: Any) -> Any:
        raise BackendError("the commit failed")

    monkeypatch.setattr(world.backend, "add_chunk_columns", refuse)
    world.write(dated(world, "a", 2, body=body))
    report = world.tick()
    assert report.unavailable is None
    assert world.embedded_texts() == texts_of(world, body)
    assert "a" not in world.state.pending
    assert world.generations() == {"a": world.doc("a", 2).generation}


def test_a_table_put_right_is_written_at_the_next_tick(
    world: World,  # noqa: F811
) -> None:
    from collective.lancedb.backend.schema import TIMESTAMP

    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_columns(world, ["modified"])
    world.write(dated(world, "a", 2, body=body))
    assert world.tick().unavailable == "lance_unavailable"
    # Put right by hand; the process forgets nothing of what it found.
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).open_table(world.chunks).add_columns(
            pa.schema([pa.field("modified", TIMESTAMP)])
        )
        backend.refresh(world.chunks)
    else:
        state = backend._table(world.chunks)
        state.schema = state.schema.append(pa.field("modified", TIMESTAMP))
        state.rows = [{**row, "modified": None} for row in state.rows]
    assert shape(world) == "current"
    report = world.tick()
    assert report.unavailable is None
    assert "a" not in world.state.pending
    assert world.generations() == {"a": world.doc("a", 2).generation}
    assert all(row["embedding_key"] for row in rows(world, "a"))
    assert {aware(r["modified"]) for r in rows(world, "a")} == {MODIFIED}
