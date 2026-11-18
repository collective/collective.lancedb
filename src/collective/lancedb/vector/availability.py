"""Whether vectors can be made, and whether the stored ones can answer.

Two small questions, kept apart because their callers stop for different
reasons. A search does not answer from a table that is still being
embedded; the worker embeds exactly then. So the worker asks only
``embed_blocker``, the search asks both, and the status page shows both.

This module imports no Plone and loads no model.
"""

from __future__ import annotations

from collective.lancedb import reasons
from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.contract import check

#: The states of a site's chunks: none yet, being embedded, complete.
ABSENT = "absent"
BUILDING = "building"
READY = "ready"


def embed_blocker(*, installed: bool, enabled: bool, threads: int | None) -> str | None:
    """Why this process may not embed now; None when it may.

    ``installed``: the embedding library can be imported. ``enabled``: the
    site has vector search turned on. ``threads``: the number of embedding
    threads set for this host, None when it is not set.
    """
    if not installed:
        return reasons.VECTOR_NOT_INSTALLED
    if not enabled:
        return reasons.VECTOR_DISABLED
    if threads is None:
        return reasons.EMBEDDING_UNAVAILABLE
    return None


def contract_reason(
    state: str, recorded: EmbeddingContract | None, current: EmbeddingContract
) -> str | None:
    """Why the chunks cannot answer for the configured model; None when
    they can.

    Only a complete table answers: the same query must not give other
    results depending on how far the embedding got.
    """
    if state != READY:
        return reasons.CHUNKS_NOT_BUILT
    return check(recorded, current)
