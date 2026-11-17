"""What the stored vectors were made with.

The chunks table holds vectors of one model, cut by one chunker. The
contract of the configured model is compared with the recorded one before
searching or embedding; when they differ, both stop until the table is
rebuilt. A contract is made from the description of the model alone, so
the comparison never loads a model.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from collective.lancedb import reasons
from collective.lancedb.embedding.models import ModelSpec
from collective.lancedb.embedding.provider import NORMALIZATION
from collective.lancedb.vector.chunker import CHUNKER_VERSION

#: The layout of the chunks table.
CHUNKS_SCHEMA = "chunks-1"

#: Results of ``check``: the reasons given to callers.
CHUNKS_NOT_BUILT = reasons.CHUNKS_NOT_BUILT
MODEL_MISMATCH = reasons.MODEL_MISMATCH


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


_TEXT_FIELDS = ("model_id", "normalization", "chunks_schema", "chunker")


def to_record(contract: EmbeddingContract) -> dict[str, str | int]:
    """The contract as a dict of built-in types, for the ZODB."""
    return {
        "model_id": contract.model_id,
        "dimension": contract.dimension,
        "normalization": contract.normalization,
        "chunks_schema": contract.chunks_schema,
        "chunker": contract.chunker,
    }


def from_record(record: Mapping[str, object] | None) -> EmbeddingContract | None:
    """Read a recorded contract; None when there is none.

    A record with a missing field or a value of the wrong type also gives
    None: it does not say what the stored vectors are, so it counts as no
    record (``check`` then answers ``"chunks_not_built"``). Fields that are
    not known here are ignored.
    """
    if not isinstance(record, Mapping):
        return None
    dimension = record.get("dimension")
    if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension < 1:
        return None
    texts = [record.get(name) for name in _TEXT_FIELDS]
    if not all(isinstance(text, str) for text in texts):
        return None
    model_id, normalization, chunks_schema, chunker = (str(text) for text in texts)
    return EmbeddingContract(
        model_id=model_id,
        dimension=dimension,
        normalization=normalization,
        chunks_schema=chunks_schema,
        chunker=chunker,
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
