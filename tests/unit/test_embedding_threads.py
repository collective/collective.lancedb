from __future__ import annotations

import pytest

from collective.lancedb.config import ConfigurationError
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.embedding.provider import embedding_threads


def test_name_of_the_variable() -> None:
    assert THREADS_ENV == "COLLECTIVE_LANCEDB_EMBEDDING_THREADS"


def test_unset_threads_means_unavailable() -> None:
    # No default: without a number chosen for this host, nothing embeds.
    assert embedding_threads({}) is None
    assert embedding_threads({"OTHER": "4"}) is None
    assert embedding_threads({THREADS_ENV: ""}) is None
    assert embedding_threads({THREADS_ENV: "  "}) is None


@pytest.mark.parametrize(("value", "threads"), [("1", 1), ("4", 4), (" 16 ", 16)])
def test_threads_are_read(value: str, threads: int) -> None:
    assert embedding_threads({THREADS_ENV: value}) == threads


@pytest.mark.parametrize(
    "value", ["0", "-1", "+2", "2.0", "two", "1e1", "0x2", "4 threads", "\uff14"]
)
def test_invalid_threads_is_an_error(value: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        embedding_threads({THREADS_ENV: value})
    assert THREADS_ENV in str(caught.value)
