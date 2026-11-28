"""The tick gives a chunks table of the older shape its key column; when it
cannot, it writes as before, unless the lease was lost. A table of another
shape is not written."""

from __future__ import annotations

import logging
from typing import Any

import pyarrow as pa
import pytest
from ZODB.POSException import ConflictError

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.schema import CHUNK_KEY_FIELD
from collective.lancedb.backend.schema import chunks_schema_without_key
from collective.lancedb.vector import vectorize

from .both import world  # noqa: F401
from .conftest import DIMENSION
from .conftest import World
from .test_cache_lookup import spec_of
from .test_reuse_vectors import rows
from .test_reuse_vectors import texts_of
from .test_reuse_vectors import words

KEY = CHUNK_KEY_FIELD.name


def keyed(world: World) -> World:  # noqa: F811
    world.cache_spec = spec_of(world)
    return world


def new_process(world: World) -> None:  # noqa: F811
    """Forget what this process found of the table, as a restart does."""
    vectorize._key_columns.pop(world.backend, None)
    vectorize._said_complete.pop(world.backend, None)


def make_table(world: World, schema: pa.Schema) -> None:  # noqa: F811
    """The chunks table as an older version made it (or another shape)."""
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).create_table(world.chunks, schema=schema)
    else:
        from collective.lancedb.backend.fake import _Table

        backend._tables[world.chunks] = _Table(schema=schema)


def drop_key_column(world: World) -> None:  # noqa: F811
    """Take the key column (and the dates after it) away again, keeping
    the rows: the table as the version before the key left it."""
    backend: Any = world.backend
    gone = [KEY, "created", "modified"]
    if hasattr(backend, "uri"):
        import lancedb

        lancedb.connect(str(backend.uri)).open_table(world.chunks).drop_columns(gone)
        backend.refresh(world.chunks)
    else:
        state = backend._table(world.chunks)
        state.schema = chunks_schema_without_key(DIMENSION)
        state.rows = [
            {k: v for k, v in row.items() if k not in gone} for row in state.rows
        ]
    new_process(world)


def shape(world: World) -> str:  # noqa: F811
    found: str = world.backend.chunk_table_shape(world.chunks, DIMENSION)
    return found


# -- the column is added --------------------------------------------------------------


def test_a_table_left_by_the_older_version_gets_the_column(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_key_column(world)
    assert shape(world) == "older"
    world.write(world.doc("a", 2, body=body))
    world.tick()
    assert shape(world) == "current"
    # The rows had no key: embedded once, now with keys.
    assert world.embedded_texts() == texts_of(world, body)
    assert all(row[KEY] for row in rows(world, "a"))
    world.model.calls.clear()
    world.write(world.doc("a", 3, body=body))
    assert world.tick().reused == 2


def test_an_older_table_found_when_vector_search_starts(world: World) -> None:  # noqa: F811
    # The record says absent, the table is there (a record taken back).
    make_table(world, chunks_schema_without_key(DIMENSION))
    keyed(world).ready(world.doc("a", 1, body=words("a", 2)))
    assert shape(world) == "current"
    assert all(row[KEY] for row in rows(world, "a"))


# -- the column cannot be added -----------------------------------------------------


def fail_adding(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    then: Any = None,
) -> list[int]:
    calls: list[int] = []

    def refuse(*args: Any, **kw: Any) -> Any:
        calls.append(1)
        if then is not None:
            then()
        raise BackendError("the commit failed")

    monkeypatch.setattr(world.backend, "add_chunk_columns", refuse)
    return calls


@pytest.mark.parametrize("absent", [True, False])
def test_when_the_column_cannot_be_added_the_tick_writes_as_before(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    absent: bool,
) -> None:
    body = words("a", 2)
    keyed(world)
    if absent:
        make_table(world, chunks_schema_without_key(DIMENSION))
    else:
        world.ready(world.doc("a", 1, body=body))
        drop_key_column(world)
    calls = fail_adding(world, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="collective.lancedb.vector.vectorize"):
        world.write(world.doc("a", 2, body=body))
        world.run()
        world.write(world.doc("a", 3, body=body))
        world.run()
    assert world.state.state == "ready"
    assert world.generations() == {"a": world.doc("a", 3).generation}
    # Embedded both times, without keys; one try and one warning.
    assert world.embedded_texts() == texts_of(world, body) * 2
    # The table has no key column: the rows have none.
    assert [row.get(KEY) for row in rows(world, "a")] == [None, None]
    assert calls == [1]
    assert caplog.text.count("could not be added") == 1
    # The next process tries again, and this time it works.
    monkeypatch.undo()
    new_process(world)
    world.write(world.doc("a", 4, body=body))
    world.run()
    assert shape(world) == "current"


@pytest.mark.parametrize("absent", [True, False])
def test_a_lease_lost_while_adding_the_column_stops_the_tick(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    absent: bool,
) -> None:
    body = words("a", 2)
    keyed(world)
    if absent:
        make_table(world, chunks_schema_without_key(DIMENSION))
    else:
        world.ready(world.doc("a", 1, body=body))
        drop_key_column(world)
    world.write(world.doc("a", 2, body=body), tell=not absent)

    def lose() -> None:
        world.lease = False

    fail_adding(world, monkeypatch, then=lose)
    ensured: list[int] = []
    original = world.backend.ensure_chunks_table

    def ensure(*args: Any, **kw: Any) -> Any:
        ensured.append(1)
        return original(*args, **kw)

    monkeypatch.setattr(world.backend, "ensure_chunks_table", ensure)
    report = world.tick()
    assert world.embedded_texts() == []
    assert ensured == []
    assert world.backend.replaces == []
    assert report.done == 0
    assert world.state.state == ("absent" if absent else "ready")
    if not absent:
        assert "a" in world.state.pending


def test_a_lease_lost_after_adding_the_column_stops_the_tick(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_key_column(world)
    original = world.backend.add_chunk_columns

    def add_then_lose(*args: Any, **kw: Any) -> Any:
        found = original(*args, **kw)
        world.lease = False
        return found

    monkeypatch.setattr(world.backend, "add_chunk_columns", add_then_lose)
    world.write(world.doc("a", 2, body=body))
    world.tick()
    assert world.embedded_texts() == []
    assert world.backend.replaces == []
    assert "a" in world.state.pending


def test_a_conflict_while_adding_the_column_is_raised(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_key_column(world)

    def conflict(*args: Any, **kw: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(world.backend, "add_chunk_columns", conflict)
    world.write(world.doc("a", 2, body=body))
    with pytest.raises(ConflictError):
        world.tick()


# -- other shapes are refused before anything is embedded -------------------------


def wrong_key() -> pa.Schema:
    return chunks_schema_without_key(DIMENSION).append(pa.field(KEY, pa.int64()))


def assert_refused(world: World, report: Any) -> None:  # noqa: F811
    assert report.unavailable == "lance_unavailable"
    assert world.embedded_texts() == []
    assert world.backend.replaces == []


def test_an_unknown_shape_is_refused_when_vector_search_starts(world: World) -> None:  # noqa: F811
    make_table(world, wrong_key())
    keyed(world).write(world.doc("a", 1, body=words("a", 2)), tell=False)
    assert_refused(world, world.tick())
    assert world.state.state == "absent"
    assert shape(world) == "other"
    with pytest.raises(SchemaMismatch):
        world.backend.ensure_chunks_table(world.chunks, DIMENSION)


def test_an_unknown_shape_later_is_refused(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    backend: Any = world.backend
    # The key column replaced by one of another type, rows kept.
    if hasattr(backend, "uri"):
        import lancedb

        table = lancedb.connect(str(backend.uri)).open_table(world.chunks)
        table.drop_columns([KEY])
        table.add_columns(pa.schema([pa.field(KEY, pa.int64())]))
        backend.refresh(world.chunks)
    else:
        state = backend._table(world.chunks)
        state.schema = wrong_key()
        state.rows = [{**row, KEY: None} for row in state.rows]
    new_process(world)
    assert shape(world) == "other"
    with caplog.at_level(logging.WARNING, logger="collective.lancedb.vector.vectorize"):
        world.write(world.doc("a", 2, body=body))
        assert_refused(world, world.tick())
        assert_refused(world, world.tick())
    assert "a" in world.state.pending
    assert world.state.state == "ready"
    assert "a shape this version does not write" in caplog.text


# -- the lease between the tries of adding the column -----------------------------


class Conflicts:
    """LanceDB's ``add_columns`` that fails once as a commit conflict does,
    running ``then`` before the backend's own retry tries again."""

    def __init__(
        self,
        world: World,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        then: Any,
    ) -> None:
        from collective.lancedb.backend import embedded as embedded_module

        backend: Any = world.backend
        if not hasattr(backend, "uri"):
            pytest.skip("the retry of commit conflicts is LanceDB's")
        monkeypatch.setattr(embedded_module, "_RETRY_WAIT", 0.0)
        handle_type = type(backend._open(world.chunks))
        original = handle_type.add_columns
        self.calls = 0

        def add_columns(handle: Any, *args: Any, **kw: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                then()
                raise RuntimeError("Commit conflict for version 7")
            return original(handle, *args, **kw)

        monkeypatch.setattr(handle_type, "add_columns", add_columns)


def older_table(world: World) -> str:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    drop_key_column(world)
    world.write(world.doc("a", 2, body=body))
    return body


def test_a_conflict_then_a_lost_lease_stops_before_trying_again(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older_table(world)

    def lose() -> None:
        world.lease = False

    conflicts = Conflicts(world, monkeypatch, lose)
    world.tick()
    assert conflicts.calls == 1
    assert shape(world) == "older"
    assert world.embedded_texts() == []
    assert world.backend.replaces == []
    assert "a" in world.state.pending


def test_a_conflict_then_a_stopped_keepalive_stops_before_trying_again(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older_table(world)

    def stop() -> None:
        world.keep_ok = False

    conflicts = Conflicts(world, monkeypatch, stop)
    world.tick()
    assert conflicts.calls == 1
    assert shape(world) == "older"
    assert world.embedded_texts() == []
    assert world.backend.replaces == []
    assert "a" in world.state.pending


def test_a_conflict_with_the_lease_kept_adds_the_column_on_the_next_try(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = older_table(world)
    conflicts = Conflicts(world, monkeypatch, lambda: None)
    world.tick()
    assert conflicts.calls == 2
    assert shape(world) == "current"
    assert world.embedded_texts() == texts_of(world, body)
    assert all(row[KEY] for row in rows(world, "a"))
