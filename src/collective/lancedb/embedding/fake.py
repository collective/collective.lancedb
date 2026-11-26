"""An embedding provider for tests: no model, no library.

A text becomes a bag of its words, each word counted in one of the
vector's positions, so texts that share words are near each other and the
same text always gives the same vector. That is enough to test everything
around a model: chunking, embedding in batches, searching and ranking.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from collections.abc import Sequence

from collective.lancedb.embedding.interfaces import Vector
from collective.lancedb.embedding.provider import check_token_count
from collective.lancedb.embedding.provider import l2_normalize

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")


class FakeEmbeddingProvider:
    """``EmbeddingProvider`` and ``TokenBoundaries`` without a model.

    A token is a word or a single symbol. ``prefix_tokens`` stands for the
    tokens a real model spends on its prefix and special tokens. A passage
    over the limit is refused; a longer query is embedded by its beginning,
    as the default model's tokenizer cuts it. A text that contains one of
    ``fail_on`` makes the call raise ``RuntimeError``.
    """

    def __init__(
        self,
        *,
        model_id: str = "fake/bag-of-words",
        dimension: int = 16,
        max_tokens: int = 32,
        prefix_tokens: int = 2,
        fail_on: Collection[str] = (),
    ) -> None:
        if dimension < 1:
            raise ValueError("dimension must be 1 or more")
        if max_tokens - prefix_tokens < 1:
            raise ValueError("the prefix leaves no room for text")
        self._model_id = model_id
        self._dimension = dimension
        self._max_tokens = max_tokens
        self._prefix_tokens = prefix_tokens
        self._fail_on = tuple(fail_on)
        #: Every call, failed ones included: ("passages" or "query", texts).
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        #: What ``state()`` answers; a test sets it to play a model that is
        #: not loaded yet.
        self.engine_state = "loaded"
        #: How often a load in the background was asked for.
        self.preloads = 0
        #: Raised by ``preload``: a model that cannot be loaded.
        self.load_error: Exception | None = None
        #: What ``revision()`` answers; None plays a model whose revision
        #: is not known.
        self.model_revision: str | None = "fake-revision-1"

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def state(self) -> str:
        return self.engine_state

    def revision(self) -> str | None:
        return self.model_revision

    def start_preload(self) -> bool:
        self.preloads += 1
        return True

    def preload(self) -> None:
        if self.load_error is not None:
            raise self.load_error
        self.engine_state = "loaded"

    # -- TokenBoundaries ----------------------------------------------------------

    def passage_budget(self) -> int:
        return self._max_tokens - self._prefix_tokens

    def offsets(self, text: str) -> list[tuple[int, int]]:
        return [match.span() for match in _TOKEN_RE.finditer(text)]

    def count(self, text: str) -> int:
        return len(_TOKEN_RE.findall(text))

    # -- EmbeddingProvider --------------------------------------------------------

    def embed_passages(self, texts: Sequence[str]) -> list[Vector]:
        for text in texts:
            check_token_count(self.count(text), limit=self.passage_budget())
        return self._embed("passages", tuple(texts))

    def embed_query(self, text: str) -> Vector:
        return self._embed("query", (text,))[0]

    def _embed(self, role: str, texts: tuple[str, ...]) -> list[Vector]:
        self.calls.append((role, texts))
        for text in texts:
            if any(marker in text for marker in self._fail_on):
                raise RuntimeError("the fake model was told to fail on this text")
        return [self._vector(self._beginning(text)) for text in texts]

    def _beginning(self, text: str) -> str:
        """What a model's tokenizer keeps of ``text``: its first tokens."""
        offsets = self.offsets(text)
        budget = self.passage_budget()
        if len(offsets) <= budget:
            return text
        return text[: offsets[budget - 1][1]]

    def _vector(self, text: str) -> Vector:
        values = [0.0] * self._dimension
        for word in _TOKEN_RE.findall(text.lower()):
            digest = hashlib.sha256(word.encode("utf-8")).digest()
            values[int.from_bytes(digest[:4], "big") % self._dimension] += 1.0
        if not any(values):
            # A text without tokens still needs a direction.
            values[0] = 1.0
        return l2_normalize(values)
