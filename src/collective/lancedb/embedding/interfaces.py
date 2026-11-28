"""What the vector code asks of an embedding model.

The chunker, the embedding step and the search take these protocols, so
they run in tests with a small stand-in and never load a model themselves.

This module imports neither Plone nor an embedding library.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

#: One embedding. A provider may hand out its own array type; nothing here
#: copies it.
Vector = Sequence[float]


class EmbeddingProvider(Protocol):
    """Turns text into vectors of one model.

    There is no method that leaves the role of the text open: a model may
    need a different prefix for queries and for passages, and the provider
    adds it.
    """

    @property
    def model_id(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    @property
    def max_tokens(self) -> int: ...

    def embed_passages(self, texts: Sequence[str]) -> list[Vector]: ...

    def embed_query(self, text: str) -> Vector: ...


class TokenBoundaries(Protocol):
    """Counts and locates the tokens of the model's tokenizer."""

    def passage_budget(self) -> int:
        """Tokens left for a passage once its prefix is counted."""
        ...

    def offsets(self, text: str) -> list[tuple[int, int]]:
        """The (start, end) character span of every token, in text order.

        Without special tokens and without truncation.
        """
        ...

    def count(self, text: str) -> int:
        """The number of tokens of ``text``, without special tokens."""
        ...
