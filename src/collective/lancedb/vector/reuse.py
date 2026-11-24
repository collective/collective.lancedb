"""The key of a chunk's vector, for using a document's own vectors again.

Each chunks row carries the key of its text and of the model that made its
vector. When a document is embedded again, a chunk whose key is among the
keys of that document's rows in the chunks table takes the stored vector
instead of going to the model: an edit that leaves the text as it was (a
title, a date) embeds nothing.

The key holds what decides a vector (``cache.fingerprint_of``: the model,
its revision, its token limit, pooling, prefix and normalization) so that
after a new revision of the model, the vectors of the older one are not
carried over edits. The format of the cache file is left out: it does not
change a vector. Without a known revision there is no key, and nothing is
used again.

A row's key and vector are always written together, in the same row
write; a write that does not know the key leaves it empty.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

import hashlib
import json

from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.vector.cache import fingerprint_of
from collective.lancedb.vector.cache import text_key

#: Fingerprint entries that do not decide a vector.
NOT_IN_KEY = ("format",)


def key_fingerprint(spec: ModelSpec | None, revision: str | None) -> str | None:
    """What the keys of vectors made with ``spec`` at ``revision`` share;
    None when it is not known (no key is made then)."""
    if spec is None:
        return None
    fingerprint = fingerprint_of(spec, revision)
    if fingerprint is None:
        return None
    kept = {
        name: value for name, value in fingerprint.items() if name not in NOT_IN_KEY
    }
    text = json.dumps(kept, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embedding_key(fingerprint: str, text: str) -> str:
    """The key of ``text``'s vector made by the model of ``fingerprint``."""
    return hashlib.sha256(f"{fingerprint}:{text_key(text)}".encode()).hexdigest()
