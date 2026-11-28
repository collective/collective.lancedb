"""The cache's lookup and sample check on a real LanceDB table: vectors come
back as float32, and the sample check must still accept them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from collective.lancedb.backend.cache import LOOKUP_SLICE
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.vector.cache import SAMPLE_SIZE
from collective.lancedb.vector.cache import CacheUse
from collective.lancedb.vector.cache import encode_fingerprint
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.cache import table_for
from collective.lancedb.vector.cache import text_key

pytestmark = pytest.mark.lancedb

DIMENSION = 8
SPEC = ModelSpec(
    model_id="fake/bag-of-words",
    dimension=DIMENSION,
    max_tokens=6,
    query_prefix="",
    passage_prefix="",
    pooling="mean",
    hf_repo=None,
    model_file=None,
)


def test_checking_then_active_then_hits_are_used(tmp_path: Path) -> None:
    model = FakeEmbeddingProvider(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)
    fingerprint = fingerprint_of(SPEC, model.model_revision)
    assert fingerprint is not None
    table = table_for(fingerprint)
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_cache_table(table, DIMENSION, encode_fingerprint(fingerprint))
    texts = [[f"t{doc}a q{doc}", f"t{doc}b r{doc}"] for doc in range(10)]
    backend.add_cache_rows(
        table,
        [
            (text_key(text), list(model._vector(text)))
            for group in texts
            for text in group
        ],
    )
    use = CacheUse(SPEC)
    use.resolve(backend, model.model_revision)
    assert use.state == "checking"
    holders = [SimpleNamespace(vectors=None) for _ in range(8)]
    known = use.known(backend, holders, texts[:8])
    assert all(found == {} for found in known)
    for holder, group in zip(holders, texts[:8], strict=True):
        holder.vectors = [model._vector(text) for text in group]
    use.settle(lambda holder: holder.vectors)
    assert use.state == "active"
    assert use.checked == SAMPLE_SIZE
    found = use.known(backend, [SimpleNamespace()], [texts[9]])
    assert set(found[0]) == {0, 1}
    for position, text in enumerate(texts[9]):
        expected = model._vector(text)
        assert (
            max(abs(a - b) for a, b in zip(found[0][position], expected, strict=True))
            < 1e-6
        )


def test_lancedb_itself_refuses_a_vector_with_a_null_element(tmp_path: Path) -> None:
    """A null element cannot reach a real cache table (LanceDB refuses the
    write); the lookup's own check of such rows is tested with the fake
    backend, and an imported file's rows are checked before they are
    written."""
    import lancedb
    import pyarrow as pa
    import pytest

    model = FakeEmbeddingProvider(dimension=DIMENSION, max_tokens=6, prefix_tokens=2)
    fingerprint = fingerprint_of(SPEC, model.model_revision)
    assert fingerprint is not None
    table = table_for(fingerprint)
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_cache_table(table, DIMENSION, encode_fingerprint(fingerprint))
    raw = lancedb.connect(str(tmp_path / "lancedb")).open_table(table)
    with pytest.raises((RuntimeError, ValueError)):
        raw.add(
            pa.Table.from_arrays(
                [
                    pa.array([text_key("h1 h2")]),
                    pa.FixedSizeListArray.from_arrays(
                        pa.array([1.0, None] + [0.0] * (DIMENSION - 2), pa.float32()),
                        DIMENSION,
                    ),
                ],
                schema=raw.schema,
            )
        )
    assert backend.count_rows(table) == 0


def test_a_lookup_of_more_keys_than_one_slice_finds_them_all(tmp_path: Path) -> None:
    # The keys are asked in slices of LOOKUP_SLICE; every slice is answered.
    fingerprint = fingerprint_of(SPEC, "rev")
    assert fingerprint is not None
    table = table_for(fingerprint)
    backend = EmbeddedBackend(tmp_path / "lancedb")
    backend.ensure_cache_table(table, DIMENSION, encode_fingerprint(fingerprint))
    texts = [f"text {number}" for number in range(LOOKUP_SLICE * 2 + 3)]
    rows = [
        (text_key(text), [float(n + 1)] * DIMENSION) for n, text in enumerate(texts)
    ]
    backend.add_cache_rows(table, rows)
    found = backend.lookup_cache(table, [key for key, _ in rows])
    assert sorted(found) == sorted(key for key, _ in rows)
    assert found[rows[-1][0]] == rows[-1][1]
