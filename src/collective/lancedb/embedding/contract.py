"""What the stored vectors were made with.

The chunks table holds vectors of one model, cut by one chunker. The
contract of the configured model is compared with the recorded one before
searching or embedding; when they differ, both stop until the table is
rebuilt. A contract is made from the description of the model alone, so
the comparison never loads a model.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

from dataclasses import dataclass

from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.provider import NORMALIZATION
from collective.lancedb.vector.chunker import CHUNKER_VERSION

#: The layout of the chunks table.
CHUNKS_SCHEMA = "chunks-1"

#: Results of ``check``; the same strings as the reasons given to callers.
CHUNKS_NOT_BUILT = "chunks_not_built"
MODEL_MISMATCH = "model_mismatch"


@dataclass(frozen=True)
class EmbeddingContract:
    model_id: str
    dimension: int
    normalization: str
    chunks_schema: str
    chunker: str


def contract_of(spec: ModelSpec) -> EmbeddingContract:
    """The contract that vectors made now with ``spec`` would have."""
    return EmbeddingContract(
        model_id=spec.model_id,
        dimension=spec.dimension,
        normalization=NORMALIZATION,
        chunks_schema=CHUNKS_SCHEMA,
        chunker=CHUNKER_VERSION,
    )


def check(recorded: EmbeddingContract | None, current: EmbeddingContract) -> str | None:
    """None when the stored vectors fit ``current``; otherwise the reason.

    ``"chunks_not_built"`` when nothing is recorded, ``"model_mismatch"``
    when any part of the contract differs.
    """
    if recorded is None:
        return CHUNKS_NOT_BUILT
    if recorded != current:
        return MODEL_MISMATCH
    return None
