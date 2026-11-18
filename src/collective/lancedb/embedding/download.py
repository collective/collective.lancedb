"""Fetch an embedding model before it is needed.

    python -m collective.lancedb.embedding.download [MODEL_ID]

The model goes to the directory named by ``FASTEMBED_CACHE_PATH``. Use it
on hosts that cannot reach the network later (copy the directory there),
and to give every host the same files: the embedding library takes the
newest revision of a model on the day it downloads it.

Exit status: 0 when the model is loaded, 1 when it cannot be fetched or
loaded, 2 when the call or the environment is wrong.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TextIO

from collective.lancedb.config import ConfigurationError
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.embedding.models import UnknownModel
from collective.lancedb.embedding.provider import EmbeddingUnavailable
from collective.lancedb.embedding.provider import FastEmbedProvider
from collective.lancedb.embedding.provider import embedding_threads
from collective.lancedb.embedding.provider import fastembed_available
from collective.lancedb.embedding.provider import resolve_spec

#: Read by the embedding library itself; this module only checks it is set.
CACHE_ENV = "FASTEMBED_CACHE_PATH"

USAGE = "usage: python -m collective.lancedb.embedding.download [MODEL_ID]"


def main(
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
) -> int:
    environ = os.environ if environ is None else environ
    out = sys.stdout if out is None else out
    if len(argv) > 1:
        print(USAGE, file=out)
        return 2
    model_id = argv[0] if argv else DEFAULT_MODEL
    cache = environ.get(CACHE_ENV, "").strip()
    if not cache:
        # The library would then use the temporary directory, which does
        # not last.
        print(f"{CACHE_ENV} is not set: name a directory that stays", file=out)
        return 2
    if not fastembed_available():
        print(
            "the embedding library is not installed: install "
            "collective.lancedb[vector]",
            file=out,
        )
        return 1
    try:
        spec = resolve_spec(model_id)
        # The number of threads does not matter for fetching; the setting
        # is used when it is there so that a wrong value shows up here too.
        threads = embedding_threads(environ) or 1
    except (UnknownModel, ConfigurationError) as exc:
        print(str(exc), file=out)
        return 2
    provider = FastEmbedProvider(spec, threads=threads, allow_download=True)
    try:
        provider.preload()
    except EmbeddingUnavailable as exc:
        print(f"cannot load {model_id}: {exc.detail or exc.reason}", file=out)
        return 1
    print(f"model: {model_id}", file=out)
    print(f"revision: {provider.revision() or 'unknown'}", file=out)
    print(f"token limit: {provider.max_tokens}", file=out)
    print(f"directory: {cache}", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
