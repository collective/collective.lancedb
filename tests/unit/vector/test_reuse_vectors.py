"""A document's own vectors are used again for the chunks whose text and
model are the same, on the fake backend and on LanceDB."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from ZODB.POSException import ConflictError

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.vector import cache as cache_module
from collective.lancedb.vector.cache import text_key
from collective.lancedb.vector.chunker import split
from collective.lancedb.vector.reuse import embedding_key
from collective.lancedb.vector.reuse import key_fingerprint
from collective.lancedb.vector.vectorize import finish_rebuild
from collective.lancedb.vector.vectorize import schedule_rebuild

from .both import world  # noqa: F401
from .conftest import DIMENSION
from .conftest import World
from .test_cache_lookup import activate
from .test_cache_lookup import make_cache
from .test_cache_lookup import spec_of


def words(prefix: str, count: int) -> str:
    """A body of ``count`` chunks of four words, each chunk its own words."""
    return " ".join(f"{prefix}{n}" for n in range(4 * count))


def texts_of(world: World, body: str) -> list[str]:  # noqa: F811
    chunks, _ = split(body, world.model)
    return [body[chunk.source_start : chunk.source_end] for chunk in chunks]


def keyed(world: World) -> World:  # noqa: F811
    world.cache_spec = spec_of(world)
    return world


def rows(world: World, uid: str) -> list[dict[str, Any]]:  # noqa: F811
    """The chunks rows of ``uid`` as they are stored, in chunk order."""
    backend: Any = world.backend
    if hasattr(backend, "uri"):
        import lancedb

        found = (
            lancedb.connect(str(backend.uri))
            .open_table(world.chunks)
            .search()
            .where(f"uid = '{uid}'")
            .limit(None)
            .to_list()
        )
    else:
        found = [row for row in backend._table(world.chunks).rows if row["uid"] == uid]
    return sorted(found, key=lambda row: row["chunk_index"])


def vectors(world: World, uid: str) -> list[list[float]]:  # noqa: F811
    return [[float(v) for v in row["vector"]] for row in rows(world, uid)]


def fingerprint(world: World) -> str:  # noqa: F811
    found = key_fingerprint(spec_of(world), world.model.model_revision)
    assert found is not None
    return found


# -- an edit that leaves the text alone ------------------------------------------------


def test_an_edit_that_keeps_the_text_embeds_nothing(world: World) -> None:  # noqa: F811
    body = words("a", 4)
    keyed(world).ready(world.doc("a", 1, body=body))
    before = vectors(world, "a")
    world.write(world.doc("a", 2, body=body))
    report = world.tick()
    assert world.embedded_texts() == []
    assert report.reused == 4
    assert world.generations() == {"a": world.doc("a", 2).generation}
    assert vectors(world, "a") == [pytest.approx(v, abs=1e-6) for v in before]


def test_a_changed_chunk_alone_goes_to_the_model(world: World) -> None:  # noqa: F811
    body = words("a", 4)
    keyed(world).ready(world.doc("a", 1, body=body))
    changed = body.replace("a9", "z9")
    world.write(world.doc("a", 2, body=changed))
    report = world.tick()
    assert world.embedded_texts() == [texts_of(world, changed)[2]]
    assert report.reused == 3


def test_chunks_that_moved_are_found_by_their_text(world: World) -> None:  # noqa: F811
    body = words("a", 3)
    keyed(world).ready(world.doc("a", 1, body=body))
    # One chunk more in front: the others move one place on.
    moved = f"{words('new', 1)} {body}"
    world.write(world.doc("a", 2, body=moved))
    report = world.tick()
    assert world.embedded_texts() == [texts_of(world, moved)[0]]
    assert report.reused == 3
    assert vectors(world, "a")[1:] == [
        pytest.approx(world.model._vector(text), abs=1e-6)
        for text in texts_of(world, body)
    ]


# -- what the key holds --------------------------------------------------------------


def test_another_revision_of_the_model_embeds_again(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    world.model.model_revision = "fake-revision-2"
    world.write(world.doc("a", 2, body=body))
    report = world.tick()
    assert world.embedded_texts() == texts_of(world, body)
    assert report.reused == 0


def test_the_format_of_the_cache_file_is_not_in_the_key(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    monkeypatch.setattr(cache_module, "FORMAT", "vector-cache-99")
    world.write(world.doc("a", 2, body=body))
    assert world.tick().reused == 2
    assert world.embedded_texts() == []


def test_rows_without_a_key_are_embedded_once(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    # Embedded before keys were made: the rows have none.
    world.ready(world.doc("a", 1, body=body))
    assert [row["embedding_key"] for row in rows(world, "a")] == [None, None]
    keyed(world)
    world.write(world.doc("a", 2, body=body))
    assert world.tick().reused == 0
    assert world.embedded_texts() == texts_of(world, body)
    assert all(row["embedding_key"] for row in rows(world, "a"))
    world.model.calls.clear()
    world.write(world.doc("a", 3, body=body))
    assert world.tick().reused == 2
    assert world.embedded_texts() == []


def test_the_rows_of_another_document_are_not_used(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    world.write(world.doc("b", 1, body=body))
    assert world.tick().reused == 0
    assert world.embedded_texts() == texts_of(world, body)


def test_every_new_row_carries_the_key_of_its_text(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    expected = [embedding_key(fingerprint(world), t) for t in texts_of(world, body)]
    # Made by the model.
    assert [row["embedding_key"] for row in rows(world, "a")] == expected
    # Used again.
    world.write(world.doc("a", 2, body=body))
    world.tick()
    assert [row["embedding_key"] for row in rows(world, "a")] == expected


def test_a_model_without_a_revision_makes_no_keys(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    world.model.model_revision = None
    keyed(world).ready(world.doc("a", 1, body=body))
    assert [row["embedding_key"] for row in rows(world, "a")] == [None, None]
    world.write(world.doc("a", 2, body=body))
    assert world.tick().reused == 0
    assert world.embedded_texts() == texts_of(world, body)


def test_the_new_rows_have_the_documents_filters_and_numbers(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body, acl=("Anonymous",)))
    world.write(world.doc("a", 2, body=body, acl=("Member",)))
    assert world.tick().reused == 2
    found = rows(world, "a")
    assert {tuple(row["allowed_roles_and_users"]) for row in found} == {("Member",)}
    assert {row["generation"] for row in found} == {world.doc("a", 2).generation}
    assert {row["body_version"] for row in found} == {2}
    assert world.chunk_counts("Anonymous") == {}


# -- the cache's check is another path -----------------------------------------------


def test_used_again_while_the_cache_is_checked_without_touching_it(
    world: World,  # noqa: F811
) -> None:
    other = words("o", 2)
    cache = make_cache(world, [])
    world.backend.add_cache_rows(
        cache_module.table_for(
            cache_module.fingerprint_of(spec_of(world), "fake-revision-1")
        ),  # type: ignore[arg-type]
        [(text_key(t), list(world.model._vector(t))) for t in texts_of(world, other)],
    )
    body = words("a", 2)
    world.ready(world.doc("a", 1, body=body))
    assert cache.state == "checking"
    counts = (cache.used, cache.checked, cache.missed)
    world.write(world.doc("a", 2, body=body))
    assert world.tick().reused == 2
    assert world.embedded_texts() == []
    assert (cache.used, cache.checked, cache.missed) == counts
    # A document the cache has: embedded by the model while it is checked.
    world.write(world.doc("o", 1, body=other))
    world.tick()
    assert world.embedded_texts() == texts_of(world, other)
    assert cache.checked == counts[1] + 2


def test_a_sample_keeps_its_place_beside_vectors_used_again(world: World) -> None:  # noqa: F811
    body = words("a", 4)
    changed = body.replace("a8", "c8").replace("a12", "c12")
    new_texts = texts_of(world, changed)[2:]
    cache = make_cache(
        world, [(text_key(t), list(world.model._vector(t))) for t in new_texts]
    )
    world.ready(world.doc("a", 1, body=body))
    assert cache.state == "checking"
    world.write(world.doc("a", 2, body=changed))
    assert world.tick().reused == 2
    # Positions 2 and 3 were checked against the model's vectors of the
    # same texts: they agree.
    assert cache.state == "checking"
    assert cache._samples_passed == 2
    assert world.embedded_texts() == new_texts
    assert vectors(world, "a")[2:] == [
        pytest.approx(world.model._vector(t), abs=1e-6) for t in new_texts
    ]


def test_vectors_of_the_active_cache_are_keyed_and_used_again(world: World) -> None:  # noqa: F811
    body = words("q", 2)
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    assert cache.table is not None
    world.backend.add_cache_rows(
        cache.table,
        [(text_key(t), list(world.model._vector(t))) for t in texts_of(world, body)],
    )
    world.write(world.doc("q", 1, body=body))
    world.tick()
    assert world.embedded_texts() == []
    expected = [embedding_key(fingerprint(world), t) for t in texts_of(world, body)]
    assert [row["embedding_key"] for row in rows(world, "q")] == expected
    used = cache.used
    world.write(world.doc("q", 2, body=body))
    assert world.tick().reused == 2
    assert cache.used == used


# -- failures and rebuilds ----------------------------------------------------------


def test_a_failed_read_of_the_rows_embeds_as_before(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))

    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendError("the read failed")

    monkeypatch.setattr(world.backend, "chunk_vectors", broken)
    world.write(world.doc("a", 2, body=body))
    report = world.tick()
    assert report.reused == 0
    assert report.failed == {}
    assert world.embedded_texts() == texts_of(world, body)
    assert world.generations() == {"a": world.doc("a", 2).generation}


def test_a_conflict_while_reading_the_rows_is_raised(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))

    def conflict(*args: Any, **kw: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(world.backend, "chunk_vectors", conflict)
    world.write(world.doc("a", 2, body=body))
    with pytest.raises(ConflictError):
        world.tick()


def test_build_the_vectors_again_uses_nothing_again(world: World) -> None:  # noqa: F811
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    assert schedule_rebuild(world.state, None) == (True, "scheduled")
    assert finish_rebuild(
        world.context(), world.backend, lease_ok=lambda: world.lease
    ) == (True, "done")
    reports = world.run()
    assert sum(report.reused for report in reports) == 0
    assert world.embedded_texts() == texts_of(world, body)
    assert all(row["embedding_key"] for row in rows(world, "a"))


def test_vectors_used_again_are_logged(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    world.write(world.doc("a", 2, body=body))
    with caplog.at_level(logging.INFO, logger="collective.lancedb.vector.vectorize"):
        world.tick()
    assert "2 chunk vectors were taken from the documents' own rows" in caplog.text


def test_nothing_is_logged_when_nothing_is_used_again(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    keyed(world).ready()
    with caplog.at_level(logging.INFO, logger="collective.lancedb.vector.vectorize"):
        world.write(world.doc("a", 1, body=words("a", 2)))
        world.tick()
    assert "own rows" not in caplog.text
    assert len(world.embedded_texts()) == 2
    assert len(vectors(world, "a")[0]) == DIMENSION


def test_a_document_embedded_whole_after_a_failed_call_counts_nothing_again(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = words("a", 2)
    keyed(world).ready(world.doc("a", 1, body=body))
    changed = body.replace("a7", "z7")
    original = world.model.embed_passages
    calls: list[int] = []

    def fail_once(texts: Any) -> Any:
        calls.append(len(texts))
        if len(calls) == 1:
            raise RuntimeError("the model failed")
        return original(texts)

    monkeypatch.setattr(world.model, "embed_passages", fail_once)
    world.write(world.doc("a", 2, body=changed))
    report = world.tick()
    # The call with the changed chunk failed: the document was embedded
    # whole by the model, and nothing of it counts as used again.
    assert calls == [1, 2]
    assert report.failed == {}
    assert report.reused == 0
    assert vectors(world, "a") == [
        pytest.approx(world.model._vector(t), abs=1e-6)
        for t in texts_of(world, changed)
    ]
