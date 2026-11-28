from __future__ import annotations

import io
from typing import Any
from typing import ClassVar

import pytest

from collective.lancedb.embedding import download
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.embedding.provider import EmbeddingUnavailable

CACHE = {"FASTEMBED_CACHE_PATH": "/var/models"}


class Loader:
    """Stands in for the provider: records how it was made and loaded."""

    made: ClassVar[list[dict[str, Any]]] = []
    error: ClassVar[Exception | None] = None

    def __init__(self, spec: Any, *, threads: int, allow_download: bool) -> None:
        Loader.made.append(
            {
                "model": spec.model_id,
                "threads": threads,
                "allow_download": allow_download,
            }
        )
        self.max_tokens = 512

    def preload(self) -> None:
        if Loader.error is not None:
            raise Loader.error

    def revision(self) -> str | None:
        return "0123abcd"


@pytest.fixture(autouse=True)
def loader(monkeypatch: pytest.MonkeyPatch) -> None:
    Loader.made = []
    Loader.error = None
    monkeypatch.setattr(download, "FastEmbedProvider", Loader)
    monkeypatch.setattr(download, "fastembed_available", lambda: True)


def run(*arguments: str, environ: dict[str, str] | None = None) -> tuple[int, str]:
    out = io.StringIO()
    code = download.main(
        list(arguments), environ=CACHE if environ is None else environ, out=out
    )
    return code, out.getvalue()


def test_default_model_is_downloaded() -> None:
    code, text = run()
    assert code == 0
    assert Loader.made == [
        {"model": DEFAULT_MODEL, "threads": 1, "allow_download": True}
    ]
    assert DEFAULT_MODEL in text
    assert "0123abcd" in text
    assert "/var/models" in text


def test_model_can_be_named() -> None:
    code, _ = run(DEFAULT_MODEL, environ={**CACHE, THREADS_ENV: "4"})
    assert code == 0
    assert Loader.made[0]["threads"] == 4


def test_cache_directory_must_be_set() -> None:
    # Without it the library downloads into the temporary directory, and
    # the next start finds nothing.
    for environ in ({}, {"FASTEMBED_CACHE_PATH": ""}, {"FASTEMBED_CACHE_PATH": "  "}):
        code, text = run(environ=environ)
        assert code == 2
        assert "FASTEMBED_CACHE_PATH" in text
    assert Loader.made == []


def test_unknown_model_is_refused() -> None:
    code, text = run("no/such-model")
    assert code == 2
    assert "no/such-model" in text
    assert Loader.made == []


def test_too_many_arguments_show_the_usage() -> None:
    code, text = run("a", "b")
    assert code == 2
    assert "usage" in text
    assert Loader.made == []


def test_missing_library_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(download, "fastembed_available", lambda: False)
    code, text = run()
    assert code == 1
    assert "[vector]" in text
    assert Loader.made == []


def test_failed_download_is_reported() -> None:
    Loader.error = EmbeddingUnavailable("embedding_unavailable", "no network")
    code, text = run()
    assert code == 1
    assert "no network" in text


def test_bad_thread_setting_is_reported() -> None:
    code, text = run(environ={**CACHE, THREADS_ENV: "many"})
    assert code == 2
    assert THREADS_ENV in text
    assert Loader.made == []
