from __future__ import annotations

import math

import pytest

from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.interfaces import EmbeddingProvider
from collective.lancedb.embedding.interfaces import TokenBoundaries
from collective.lancedb.embedding.provider import EmbeddingInputTooLong
from collective.lancedb.vector.chunker import split


def cosine(left: object, right: object) -> float:
    return math.fsum(a * b for a, b in zip(left, right, strict=True))  # type: ignore[call-overload]


def test_fake_fills_both_roles() -> None:
    fake = FakeEmbeddingProvider()
    provider: EmbeddingProvider = fake
    boundaries: TokenBoundaries = fake
    assert provider.model_id == "fake/bag-of-words"
    assert provider.dimension == 16
    assert provider.max_tokens == 32
    assert boundaries.passage_budget() == 30


def test_vectors_are_unit_length_and_repeatable() -> None:
    fake = FakeEmbeddingProvider(dimension=8)
    first = fake.embed_passages(["one two three", "", "!!!"])
    again = FakeEmbeddingProvider(dimension=8).embed_passages(
        ["one two three", "", "!!!"]
    )
    assert first == again
    for vector in first:
        assert len(vector) == 8
        assert math.hypot(*vector) == pytest.approx(1.0)


def test_shared_words_bring_texts_closer() -> None:
    fake = FakeEmbeddingProvider(dimension=64)
    query = fake.embed_query("search permissions")
    near, far = fake.embed_passages(
        ["permissions of a search result", "bananas are yellow"]
    )
    assert cosine(query, near) > cosine(query, far)
    # Case and word order do not matter; a query equals the same passage.
    assert fake.embed_query("B a") == fake.embed_passages(["a b"])[0]


def test_calls_are_recorded() -> None:
    fake = FakeEmbeddingProvider()
    fake.embed_passages(["a", "b"])
    fake.embed_query("c")
    fake.embed_passages([])
    assert fake.calls == [("passages", ("a", "b")), ("query", ("c",)), ("passages", ())]


def test_tokens_are_words_and_symbols() -> None:
    fake = FakeEmbeddingProvider()
    assert fake.offsets("Hello, wide  world.") == [
        (0, 5),
        (5, 6),
        (7, 11),
        (13, 18),
        (18, 19),
    ]
    assert fake.count("Hello, wide  world.") == 5
    assert fake.count("") == 0


def test_text_over_the_limit_is_refused() -> None:
    fake = FakeEmbeddingProvider(max_tokens=6, prefix_tokens=2)
    fake.embed_passages(["a b c d"])
    with pytest.raises(EmbeddingInputTooLong):
        fake.embed_passages(["a", "a b c d e"])
    # A refused call embeds nothing.
    assert fake.calls == [("passages", ("a b c d",))]


def test_a_query_over_the_limit_is_embedded_by_its_beginning() -> None:
    # As a model's tokenizer does: the words past the limit are dropped.
    fake = FakeEmbeddingProvider(max_tokens=6, prefix_tokens=2)
    long = "a b c d e f g"
    assert fake.embed_query(long) == fake.embed_query("a b c d")
    assert fake.calls[0] == ("query", (long,))


def test_scripted_failure() -> None:
    fake = FakeEmbeddingProvider(fail_on=("poison",))
    fake.embed_passages(["fine"])
    with pytest.raises(RuntimeError):
        fake.embed_passages(["fine", "a poison pill"])
    with pytest.raises(RuntimeError):
        fake.embed_query("poison")
    # The failing calls are recorded too: tests count the attempts.
    assert len(fake.calls) == 3


def test_chunker_works_with_the_fake() -> None:
    fake = FakeEmbeddingProvider(max_tokens=10, prefix_tokens=2)
    text = "one two three four five six. seven eight nine ten eleven."
    chunks, truncated = split(text, fake)
    assert not truncated
    assert [chunk.token_count for chunk in chunks] == [7, 6]
    parts = [text[chunk.source_start : chunk.source_end] for chunk in chunks]
    assert len(fake.embed_passages(parts)) == 2


def test_bad_settings_are_refused() -> None:
    for settings in ({"dimension": 0}, {"max_tokens": 2, "prefix_tokens": 2}):
        with pytest.raises(ValueError):
            FakeEmbeddingProvider(**settings)  # type: ignore[arg-type]
