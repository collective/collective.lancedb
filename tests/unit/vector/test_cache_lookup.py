"""The tick looks texts up in the vector cache before it embeds them."""

from __future__ import annotations

import math
from typing import Any

import pytest

from collective.lancedb.backend.errors import BackendError
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.vector import cache as cache_module
from collective.lancedb.vector.cache import CacheUse
from collective.lancedb.vector.cache import encode_fingerprint
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.cache import table_for
from collective.lancedb.vector.cache import text_key
from collective.lancedb.vector.chunker import split

from .conftest import BUDGET
from .conftest import DIMENSION
from .conftest import World
from .conftest import body_of


def spec_of(world: World) -> ModelSpec:
    return ModelSpec(
        model_id=world.model.model_id,
        dimension=DIMENSION,
        max_tokens=BUDGET + 2,
        query_prefix="",
        passage_prefix="",
        pooling="mean",
        hf_repo=None,
        model_file=None,
    )


def chunk_texts(world: World, body: str) -> list[str]:
    chunks, _ = split(body, world.model)
    return [body[chunk.source_start : chunk.source_end] for chunk in chunks]


def make_cache(world: World, rows: list[tuple[str, list[float]]]) -> CacheUse:
    spec = spec_of(world)
    fingerprint = fingerprint_of(spec, world.model.model_revision)
    assert fingerprint is not None
    table = table_for(fingerprint)
    world.backend.ensure_cache_table(table, DIMENSION, encode_fingerprint(fingerprint))
    if rows:
        world.backend.add_cache_rows(table, rows)
    world.cache = CacheUse(spec)
    return world.cache


def model_rows(world: World, *bodies: str) -> list[tuple[str, list[float]]]:
    """Cache rows with the model's own vectors of the chunks of ``bodies``."""
    rows = []
    for body in bodies:
        for text in chunk_texts(world, body):
            rows.append((text_key(text), list(world.model._vector(text))))
    return rows


def stored_vectors(world: World) -> dict[tuple[str, int], tuple[str, list[float]]]:
    """(uid, chunk index) -> (the chunk's text, its stored vector)."""
    bodies = {
        record.uid: record.body
        for record in world.backend.read_records(world.documents, "/site", limit=10_000)
    }
    found = {}
    for row in world.backend._table(world.chunks).rows:
        text = bodies[row["uid"]][row["source_start"] : row["source_end"]]
        found[(row["uid"], row["chunk_index"])] = (text, list(row["vector"]))
    return found


def activate(world: World, cache: CacheUse) -> None:
    """Pass the sample: 8 documents of 2 chunks give 16 hits to compare."""
    bodies = [body_of(2, f"warm{number}") for number in range(8)]
    world.backend.add_cache_rows(
        cache.table or _table(world), model_rows(world, *bodies)
    )
    world.write(
        *(world.doc(f"warm{number}", body=body) for number, body in enumerate(bodies))
    )
    world.run()
    assert cache.state == "active", cache.shown()
    world.model.calls.clear()
    world.embed_sizes.clear()


def _table(world: World) -> Any:
    fingerprint = fingerprint_of(spec_of(world), world.model.model_revision)
    assert fingerprint is not None
    return table_for(fingerprint)


def test_without_a_cache_table_nothing_is_looked_up(world: World) -> None:
    world.cache = CacheUse(spec_of(world))
    world.ready(world.doc("a"))
    assert world.cache.state == "absent"
    world.write(world.doc("b"))
    world.tick()
    assert world.embedded_texts() == chunk_texts(world, world.doc("b").body)


def test_hits_are_embedded_again_until_the_sample_passed(world: World) -> None:
    body = body_of(3, "alpha")
    cache = make_cache(world, model_rows(world, body))
    world.ready()
    world.write(world.doc("a", body=body))
    world.tick()
    # Checking: every hit went to the model, and the model's vectors were
    # written.
    assert world.embedded_texts() == chunk_texts(world, body)
    assert cache.state == "checking"
    assert (cache.checked, cache.used) == (3, 0)


def test_after_the_sample_hits_are_not_embedded(world: World) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    body = body_of(3, "beta")
    world.backend.add_cache_rows(cache.table, model_rows(world, body))
    world.write(world.doc("b", body=body))
    world.tick()
    assert world.embedded_texts() == []
    assert cache.used == 3


def test_hits_and_misses_keep_each_chunk_with_its_own_vector(world: World) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    # Every chunk has its own words, so a vector moved to another position
    # would not be the vector of the chunk's text.
    body = " ".join(f"p{number} q{number} r{number} s{number}" for number in range(6))
    texts = chunk_texts(world, body)
    assert len(texts) == 6
    # The cache has the 2nd, 3rd and 5th chunk, the last one twice in one
    # write; the others go to the model.
    known = [texts[1], texts[2], texts[4], texts[4]]
    world.backend.add_cache_rows(
        cache.table,
        [(text_key(text), list(world.model._vector(text))) for text in known],
    )
    world.write(world.doc("m", body=body))
    world.tick()
    assert world.embedded_texts() == [texts[0], texts[3], texts[5]]
    stored = stored_vectors(world)
    for index, text in enumerate(texts):
        got_text, vector = stored[("m", index)]
        assert got_text == text
        assert vector == pytest.approx(list(world.model._vector(text)), abs=1e-6)


def test_the_cache_never_gets_the_worker_s_vectors(world: World) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    rows = world.backend.count_rows(cache.table)
    world.write(world.doc("new", body=body_of(4, "fresh")))
    world.tick()
    assert world.embedded_texts()
    assert world.backend.count_rows(cache.table) == rows


def test_a_pending_document_with_the_same_generation_is_looked_up(
    world: World,
) -> None:
    cache = make_cache(world, [])
    world.ready(world.doc("a", body=body_of(2, "gamma")))
    activate(world, cache)
    world.backend.add_cache_rows(cache.table, model_rows(world, body_of(2, "gamma")))
    world.state.add_pending("a")
    world.tick()
    assert world.embedded_texts() == []


def test_a_sample_that_differs_refuses_the_table(world: World) -> None:
    bodies = [body_of(2, f"bad{number}") for number in range(8)]
    rows = []
    for body in bodies:
        for text in chunk_texts(world, body):
            vector = list(world.model._vector(text))
            # Another model's vector of the same text.
            rows.append((text_key(text), [*vector[1:], vector[0]]))
    cache = make_cache(world, rows)
    world.ready()
    world.write(
        *(world.doc(f"bad{number}", body=body) for number, body in enumerate(bodies))
    )
    world.run()
    assert (cache.state, cache.reason) == ("refused", "sample_mismatch")
    # Nothing of the table reached the chunks.
    for (_uid, _index), (text, vector) in stored_vectors(world).items():
        assert vector == pytest.approx(list(world.model._vector(text)), abs=1e-6)
    world.model.calls.clear()
    # Another document with the same text: the cache has it, but is not
    # used (the document's own vectors are not this one's).
    world.write(world.doc("bad8", body=bodies[0]))
    world.tick()
    assert world.embedded_texts() == chunk_texts(world, bodies[0])


def test_a_small_cache_stays_checking_and_costs_only_embeddings(world: World) -> None:
    body = body_of(2, "tiny")
    cache = make_cache(world, model_rows(world, body))
    world.ready()
    world.write(world.doc("t", body=body))
    world.run()
    assert cache.state == "checking"
    assert world.embedded_texts() == chunk_texts(world, body)


@pytest.mark.parametrize(
    "bad",
    [
        [0.0] * DIMENSION,
        [math.nan] + [0.0] * (DIMENSION - 1),
        [1.0] * (DIMENSION - 1),
        [1.0, None] + [0.0] * (DIMENSION - 2),
    ],
    ids=["zero", "nan", "short", "null-element"],
)
def test_a_row_that_is_not_a_vector_is_embedded_instead(
    world: World, bad: list[float]
) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    body = "d1 d2 d3 d4 e1 e2 e3 e4"
    good, broken = chunk_texts(world, body)
    world.backend.add_cache_rows(
        cache.table, [(text_key(good), list(world.model._vector(good)))]
    )
    # Written past the backend's checks, as a damaged file could leave it.
    world.backend._table(cache.table).rows.append(
        {"text_sha256": text_key(broken), "vector": bad}
    )
    world.write(world.doc("d", body=body))
    report = world.tick()
    assert world.embedded_texts() == [broken]
    assert report.failed == {}
    assert cache.rejected == 1
    assert cache.state == "active"
    assert "d" not in world.state.pending and "d" not in world.state.failed


def test_failed_lookups_fall_back_to_the_model(world: World, monkeypatch: Any) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    calls = []

    def broken(table: Any, keys: Any) -> Any:
        calls.append(table)
        raise BackendError("the cache table cannot be read")

    monkeypatch.setattr(world.backend, "lookup_cache", broken)
    for number in range(2):
        world.write(world.doc(f"x{number}", body=body_of(1, f"x{number}")))
        report = world.tick()
        assert report.failed == {}
        assert cache.state == "active"
    world.write(world.doc("x2", body=body_of(1, "x2")))
    world.tick()
    assert (cache.state, cache.reason) == ("refused", "unreadable")
    world.write(world.doc("x3", body=body_of(1, "x3")))
    world.tick()
    assert len(calls) == 3


def test_an_unknown_revision_uses_no_cache(world: World) -> None:
    body = body_of(2, "eps")
    cache = make_cache(world, model_rows(world, body))
    world.model.model_revision = None
    world.ready()
    world.write(world.doc("e", body=body))
    world.tick()
    assert (cache.state, cache.reason) == ("refused", "revision_unknown")


def test_a_table_with_another_fingerprint_is_not_used(world: World) -> None:
    spec = spec_of(world)
    fingerprint = fingerprint_of(spec, world.model.model_revision)
    assert fingerprint is not None
    other = dict(fingerprint, passage_prefix="passage: ")
    world.backend.ensure_cache_table(
        table_for(fingerprint), DIMENSION, encode_fingerprint(other)
    )
    world.cache = CacheUse(spec)
    world.ready()
    world.write(world.doc("f"))
    world.tick()
    assert (world.cache.state, world.cache.reason) == (
        "refused",
        "fingerprint_mismatch",
    )


def test_sample_numbers_are_the_ones_named(world: World) -> None:
    assert cache_module.SAMPLE_SIZE == 16
    assert cache_module.SAMPLE_TOLERANCE == 1e-4


def test_the_worker_s_context_finds_the_process_cache_of_its_backend(
    world: World,
) -> None:
    from dataclasses import replace

    from collective.lancedb.vector.cache import forget_cache_uses
    from collective.lancedb.vector.cache import peek_cache_use
    from collective.lancedb.vector.vectorize import run_tick

    forget_cache_uses()
    body = body_of(2, "zeta")
    make_cache(world, model_rows(world, body))
    world.cache = None
    world.ready()
    world.write(world.doc("z", body=body))
    context = replace(world.context(), cache_spec=spec_of(world))
    run_tick(
        context,
        world.backend,
        clock=lambda: world.now,
        lease_ok=lambda: True,
        keepalive=world.keepalive,
    )
    use = peek_cache_use(world.backend, world.model.model_id)
    assert use is not None and use.state == "checking" and use.checked == 2
    forget_cache_uses()


def test_only_failures_in_a_row_stop_the_lookups(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = make_cache(world, [])
    world.ready()
    activate(world, cache)
    real = world.backend.lookup_cache
    answers = iter([False, False, True, False, False, True])

    def flaky(table: Any, keys: Any) -> Any:
        if not next(answers):
            raise BackendError("the cache table cannot be read")
        return real(table, keys)

    monkeypatch.setattr(world.backend, "lookup_cache", flaky)
    for number in range(6):
        world.write(world.doc(f"y{number}", body=body_of(1, f"y{number}")))
        world.tick()
    assert cache.state == "active"


def test_one_document_again_and_again_does_not_pass_the_sample(world: World) -> None:
    body = "s1 s2 s3 s4 t1 t2 t3 t4 u1 u2 u3 u4"
    cache = make_cache(world, model_rows(world, body))
    world.ready()
    for generation in range(1, 12):
        # Without its own rows (gone as with an ACL change before it was
        # embedded), so that the cache is looked up every time.
        world.backend.delete_chunks(world.chunks, ["same"])
        world.write(world.doc("same", generation, body=body))
        world.tick()
    # Two hits of one document, however often it comes: still checking.
    assert cache.state == "checking"
    assert cache.checked >= 16


def eight_bodies(word: str) -> list[str]:
    """Eight bodies of two chunks each, every chunk its own words."""
    return [" ".join(f"{word}{n}{letter}" for letter in "abcdefgh") for n in range(8)]


def test_hits_of_a_failed_embedding_go_back_to_the_sample(world: World) -> None:
    bodies = eight_bodies("k")
    cache = make_cache(world, model_rows(world, *bodies))
    world.ready()
    # The model fails on every text of these documents in the first round.
    world.model._fail_on = ("k",)
    world.write(*(world.doc(f"k{n}", body=body) for n, body in enumerate(bodies)))
    world.tick()
    assert cache.state == "checking"
    # Places taken but never compared were given back.
    assert cache._sampled == {}
    world.model._fail_on = ()
    world.run()
    assert cache.state == "active"


def test_a_document_that_keeps_failing_leaves_nothing_behind(world: World) -> None:
    body = eight_bodies("v")[0]
    cache = make_cache(world, model_rows(world, body))
    world.ready()
    world.model._fail_on = ("v",)
    for generation in range(1, 20):
        world.write(world.doc("v0", generation, body=body))
        world.tick()
    assert cache.state == "checking"
    assert cache._sampled == {}
    assert cache._pending == []


def test_hits_of_documents_the_tick_had_no_time_for_go_back(world: World) -> None:
    bodies = eight_bodies("m")
    cache = make_cache(world, model_rows(world, *bodies))
    world.ready()
    # Every call to the model takes longer than a tick may: one document
    # per tick, the others wait.
    world.seconds_per_call = 10.0
    world.write(*(world.doc(f"m{n}", body=body) for n, body in enumerate(bodies)))
    world.tick()
    assert set(cache._sampled.values()) <= {2}
    assert len(cache._sampled) <= 1
    world.run()
    assert cache.state == "active"


def test_a_tick_that_raised_leaves_no_reservation(world: World) -> None:
    from types import SimpleNamespace

    bodies = eight_bodies("r")
    cache = make_cache(world, model_rows(world, *bodies))
    cache.resolve(world.backend, world.model.model_revision)
    texts = [chunk_texts(world, body) for body in bodies]
    holders = [SimpleNamespace() for _ in bodies]
    names = [("/site", f"r{n}") for n in range(8)]
    cache.known(world.backend, holders, texts, names)
    assert len(cache._pending) == 16
    # The tick raised before settle: the next lookup starts afresh.
    cache.known(world.backend, holders[:1], texts[:1], names[:1])
    assert len(cache._pending) == 2
    assert cache._sampled == {}
