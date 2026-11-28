"""The vector cache table: the same tests against every backend."""

from __future__ import annotations

import hashlib
import math
from typing import Any

import pytest

from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.schema import cache_table_name

DIMENSION = 3
FINGERPRINT = b'{"format": "vector-cache-1", "model_id": "m"}'
OTHER = b'{"format": "vector-cache-1", "model_id": "other"}'
TABLE = cache_table_name(hashlib.sha256(FINGERPRINT).hexdigest())


def key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def cache(harness: Any) -> Any:
    assert harness.backend.ensure_cache_table(TABLE, DIMENSION, FINGERPRINT) is True
    return harness.backend


def test_creating_again_with_the_same_fingerprint_is_no_change(cache: Any) -> None:
    assert cache.ensure_cache_table(TABLE, DIMENSION, FINGERPRINT) is False
    assert cache.cache_metadata(TABLE) == FINGERPRINT


def test_another_fingerprint_or_dimension_is_refused(cache: Any) -> None:
    with pytest.raises(SchemaMismatch):
        cache.ensure_cache_table(TABLE, DIMENSION, OTHER)
    with pytest.raises(SchemaMismatch):
        cache.ensure_cache_table(TABLE, DIMENSION + 1, FINGERPRINT)


def test_rows_are_found_by_key(cache: Any) -> None:
    result = cache.add_cache_rows(
        TABLE, [(key("a"), [1.0, 0.0, 0.0]), (key("b"), [0.0, 1.0, 0.0])]
    )
    assert (result.inserted, result.present, result.duplicates) == (2, 0, 0)
    found = cache.lookup_cache(TABLE, [key("a"), key("missing")])
    assert list(found) == [key("a")]
    assert found[key("a")] == pytest.approx([1.0, 0.0, 0.0])
    assert cache.lookup_cache(TABLE, []) == {}


def test_a_key_in_the_table_is_never_replaced(cache: Any) -> None:
    cache.add_cache_rows(TABLE, [(key("a"), [1.0, 0.0, 0.0])])
    result = cache.add_cache_rows(
        TABLE, [(key("a"), [0.0, 0.0, 1.0]), (key("b"), [0.0, 1.0, 0.0])]
    )
    assert (result.inserted, result.present) == (1, 1)
    assert cache.lookup_cache(TABLE, [key("a")])[key("a")] == pytest.approx(
        [1.0, 0.0, 0.0]
    )
    assert cache.count_rows(TABLE) == 2


def test_the_same_new_key_twice_in_one_call_is_one_row(cache: Any) -> None:
    # LanceDB's merge would insert both: the backend removes the repeat.
    result = cache.add_cache_rows(
        TABLE,
        [
            (key("a"), [1.0, 0.0, 0.0]),
            (key("a"), [0.0, 1.0, 0.0]),
            (key("a"), [0.0, 0.0, 1.0]),
            (key("b"), [0.0, 1.0, 0.0]),
        ],
    )
    assert (result.inserted, result.present, result.duplicates) == (2, 0, 2)
    assert cache.count_rows(TABLE) == 2
    assert cache.lookup_cache(TABLE, [key("a")])[key("a")] == pytest.approx(
        [1.0, 0.0, 0.0]
    )


def test_a_run_again_adds_nothing(cache: Any) -> None:
    rows = [(key(text), [1.0, 0.0, 0.0]) for text in "abc"]
    cache.add_cache_rows(TABLE, rows)
    result = cache.add_cache_rows(TABLE, rows)
    assert (result.inserted, result.present) == (0, 3)
    assert cache.count_rows(TABLE) == 3


@pytest.mark.parametrize(
    "rows",
    [
        [("not-a-key", [1.0, 0.0, 0.0])],
        [(key("a").upper(), [1.0, 0.0, 0.0])],
        [(key("a"), [1.0, 0.0])],
        [(key("a"), [math.nan, 0.0, 0.0])],
        [(key("a"), [math.inf, 0.0, 0.0])],
    ],
)
def test_malformed_rows_are_refused_and_nothing_is_written(
    cache: Any, rows: list[Any]
) -> None:
    with pytest.raises(ValueError):
        cache.add_cache_rows(TABLE, [(key("ok"), [1.0, 0.0, 0.0]), *rows])
    assert cache.count_rows(TABLE) == 0


def test_a_lookup_with_a_malformed_key_is_refused(cache: Any) -> None:
    with pytest.raises(ValueError):
        cache.lookup_cache(TABLE, ["x' OR 'a' = 'a"])


def test_every_row_comes_back_in_batches(cache: Any) -> None:
    rows = [(key(str(number)), [float(number), 1.0, 0.0]) for number in range(7)]
    cache.add_cache_rows(TABLE, rows)
    batches = list(cache.cache_batches(TABLE, batch_size=3))
    assert all(len(batch) <= 3 for batch in batches)
    got = {name: vector for batch in batches for name, vector in batch}
    assert set(got) == {name for name, _ in rows}
    assert got[key("4")] == pytest.approx([4.0, 1.0, 0.0])


def test_maintenance_keeps_the_rows_and_the_fingerprint(cache: Any) -> None:
    cache.add_cache_rows(TABLE, [(key("a"), [1.0, 0.0, 0.0])])
    cache.add_cache_rows(TABLE, [(key("b"), [0.0, 1.0, 0.0])])
    cache.maintain(
        TABLE, MaintenancePolicy(retention_seconds=0, allow_zero_retention=True)
    )
    assert cache.count_rows(TABLE) == 2
    assert cache.cache_metadata(TABLE) == FINGERPRINT
    assert set(cache.lookup_cache(TABLE, [key("a"), key("b")])) == {key("a"), key("b")}


def test_a_reader_reads_the_cache_and_cannot_write_it(harness: Any, cache: Any) -> None:
    cache.add_cache_rows(TABLE, [(key("a"), [1.0, 0.0, 0.0])])
    reader = harness.reader()
    reader.refresh(TABLE)
    assert set(reader.lookup_cache(TABLE, [key("a")])) == {key("a")}
    assert reader.cache_metadata(TABLE) == FINGERPRINT
    with pytest.raises(ReadOnlyError):
        reader.add_cache_rows(TABLE, [(key("b"), [0.0, 1.0, 0.0])])
    with pytest.raises(ReadOnlyError):
        reader.ensure_cache_table(TABLE, DIMENSION, FINGERPRINT)


def test_the_site_of_a_documents_table_is_found(harness: Any) -> None:
    assert harness.backend.first_site_id(harness.table) is None
    harness.write(harness.record("a"))
    assert harness.backend.first_site_id(harness.table) == harness.site_id


def test_the_width_of_the_vectors_is_read(cache: Any, harness: Any) -> None:
    assert cache.cache_dimension(TABLE) == DIMENSION
    assert harness.backend.cache_dimension(harness.table) is None
