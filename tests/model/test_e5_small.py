"""The default model, loaded for real.

Not part of CI: the model is several hundred megabytes. Run these before
raising the version of the embedding library and before a release:

    LANCEDB_TEST_MODEL=1 FASTEMBED_CACHE_PATH=<directory> pytest tests/model

Without ``LANCEDB_TEST_MODEL`` the tests are skipped. The model is taken
from ``FASTEMBED_CACHE_PATH`` and downloaded there if it is missing.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path

import pytest

from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import MODELS
from collective.lancedb.embedding.provider import EmbeddingInputTooLong
from collective.lancedb.embedding.provider import FastEmbedProvider
from collective.lancedb.vector.chunker import MAX_CHUNKS_PER_DOCUMENT
from collective.lancedb.vector.chunker import split

pytestmark = [
    pytest.mark.model,
    pytest.mark.skipif(
        not os.environ.get("LANCEDB_TEST_MODEL"),
        reason="set LANCEDB_TEST_MODEL=1 to load the real model",
    ),
]

SENTENCES = [
    "The catalog indexes the text of every document.",
    "Search results are checked against the permissions of the user.",
    "A reader process never writes to the tables.",
    "\u691c\u7d22\u7d50\u679c\u306f\u6a29\u9650\u3067\u7d5e\u308a\u8fbc\u307e\u308c\u307e\u3059\u3002",
    "Bananas are rich in potassium.",
]
#: The first four values of the passage vector of each sentence, recorded
#: with fastembed 0.9.1 and onnxruntime 1.31.1.
REFERENCE = [
    [0.053478, -0.020978, -0.028918, -0.072101],
    [0.049588, -0.012369, 0.000625, -0.0607],
    [0.033193, 0.002568, -0.019132, -0.067038],
    [0.079012, -0.054329, -0.036613, -0.069553],
    [0.026218, 0.013822, 0.028692, -0.063335],
]


def cosine(left: list[float], right: list[float]) -> float:
    return math.fsum(a * b for a, b in zip(left, right, strict=True))


@pytest.fixture(scope="module")
def provider() -> FastEmbedProvider:
    made = FastEmbedProvider(MODELS[DEFAULT_MODEL], threads=2, allow_download=True)
    made.preload()
    return made


def test_dimension_and_unit_norm(provider: FastEmbedProvider) -> None:
    assert provider.state() == "loaded"
    assert provider.dimension == 384
    vectors = provider.embed_passages(SENTENCES)
    assert len(vectors) == len(SENTENCES)
    for vector in [*vectors, provider.embed_query(SENTENCES[0])]:
        assert len(vector) == 384
        assert math.hypot(*vector) == pytest.approx(1.0, abs=1e-9)
    print("revision:", provider.revision())


def test_query_and_passage_prefix_change_vector(provider: FastEmbedProvider) -> None:
    text = SENTENCES[0]
    passage = list(provider.embed_passages([text])[0])
    query = list(provider.embed_query(text))
    similarity = cosine(passage, query)
    assert similarity < 0.999
    assert similarity > 0.8


def test_similar_sentences_are_closer(provider: FastEmbedProvider) -> None:
    vectors = [list(vector) for vector in provider.embed_passages(SENTENCES)]
    query = list(provider.embed_query("Who is allowed to see a search result?"))
    scores = [cosine(query, vector) for vector in vectors]
    assert scores.index(max(scores)) == 1
    # The same statement in Japanese is nearer than the one about fruit.
    assert scores[3] > scores[4]


def test_token_budget_matches_tokenizer(provider: FastEmbedProvider) -> None:
    assert provider.max_tokens == 512
    budget = provider.passage_budget()
    assert 500 <= budget < 512
    text = " ".join(SENTENCES[:3] * 60)
    chunks, truncated = split(text, provider)
    assert not truncated
    assert len(chunks) > 1
    parts = [text[chunk.source_start : chunk.source_end] for chunk in chunks]
    assert all(provider.count(part) <= budget for part in parts)
    assert max(chunk.token_count for chunk in chunks) > budget * 0.7
    # Every chunk is taken by the model without being cut.
    assert len(provider.embed_passages(parts)) == len(parts)
    with pytest.raises(EmbeddingInputTooLong):
        provider.embed_passages([text])
    offsets = provider.offsets(SENTENCES[3])
    assert offsets and offsets[-1][1] == len(SENTENCES[3])


def test_docs_name_the_token_budget(provider: FastEmbedProvider) -> None:
    """The chunk size in tokens and the tokens of the largest document
    embedded, as docs/vector.md gives them, are the tokenizer's budget."""
    docs = Path(__file__).resolve().parents[2] / "docs" / "vector.md"
    text = docs.read_text(encoding="utf-8")
    found = re.search(r"a\s+chunk\s+has\s+at\s+most\s+(\d+)\s+tokens", text)
    assert found is not None
    assert int(found.group(1)) == provider.passage_budget()
    limit = re.search(
        r"at\s+most\s+(\d+)\s+chunks\s+of\s+a\s+document\s+are\s+embedded", text
    )
    assert limit is not None
    assert int(limit.group(1)) == MAX_CHUNKS_PER_DOCUMENT
    total = MAX_CHUNKS_PER_DOCUMENT * provider.passage_budget()
    assert re.search(rf"hold\s+at\s+most\s+about\s+{round(total, -4):,}\s+tokens", text)


def test_reference_vectors(provider: FastEmbedProvider) -> None:
    vectors = [list(vector[:4]) for vector in provider.embed_passages(SENTENCES)]
    # To record new values: print [[round(v, 6) for v in vector] for vector in vectors].
    for vector, expected in zip(vectors, REFERENCE, strict=True):
        assert vector == pytest.approx(expected, abs=1e-4)


def test_a_long_query_is_embedded_by_its_beginning(provider: FastEmbedProvider) -> None:
    text = " ".join(SENTENCES[:3] * 60)
    query = "query: " + text
    # The model takes 512 tokens: 510 of the text and its two special ones.
    offsets = provider.offsets(query)
    assert len(offsets) > 512
    head = query[: offsets[509][1]][len("query: ") :]
    whole = list(provider.embed_query(text))
    assert cosine(whole, list(provider.embed_query(head))) > 0.9999
