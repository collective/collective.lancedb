"""The enumeration of the documents a text query matches.

For each positive leaf x:

- I_x: the rows the ICU full-text search matched (title, description and
  body columns), taken without reading them again;
- N_x: the candidates from the ngram columns of the title and the
  description, which must hold every bigram of the leaf;
- Mtd_x: the rows whose normalized title or description contains the leaf.

R_x = I_x | (N_x & Mtd_x). A one-character leaf has no ngram candidates:
R_x = I_x. AND is the intersection of the positive children minus the
negated leaves, OR the union.

The result is either the complete set with ranks, or "not complete" with a
reason; a partial set is never returned. This module calls the source for
the leaves and never imports LanceDB.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from typing import Protocol

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Leaf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.ast import positive_leaves

INCOMPLETE = "incomplete"
LANCE_TIMEOUT = "lance_timeout"
ROW_BATCH = 1_000

# Replaced in the tests.
_clock = time.monotonic


#: (ICU words matched, best BM25 score, ngram words matched, best ngram
#: score). The two scores are on different scales.
KeywordScore = tuple[int, float, int, float]


@dataclass(frozen=True)
class FullTextResult:
    """``ranks`` maps each UID to its rank, from 1, when ``complete``."""

    complete: bool
    ranks: Mapping[str, int] = field(default_factory=dict)
    reason: str | None = None
    #: uid -> what its rank was decided by, when it was asked for: the
    #: number of words matched by the ICU tokenizer, their best BM25 score,
    #: the number matched through ngrams only, their best score. For
    #: explaining a ranking; the ranks do not depend on it.
    scores: Mapping[str, KeywordScore] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.complete and self.reason is not None:
            raise ValueError("a complete result has no reason")
        if not self.complete and (self.reason is None or self.ranks):
            raise ValueError("an incomplete result has a reason and no ranks")


# (UID -> score, evidence that no limit cut the result)
LeafCall = Callable[[], tuple[dict[str, float], bool]]


class FullTextSource(Protocol):
    def icu_calls(self, leaf: Leaf) -> Sequence[LeafCall]: ...

    def ngram_calls(self, leaf: Leaf) -> Sequence[LeafCall]: ...

    def read_title_description(
        self, uids: Sequence[str]
    ) -> list[tuple[str, tuple[str, str]]]:
        """(UID, (normalized title, normalized description)); never the body."""
        ...


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _LeafHits:
    icu: dict[str, float]
    # Rows true through a confirmed ngram candidate only (not in icu).
    ngram: dict[str, float]

    def rows(self) -> set[str]:
        return set(self.icu) | set(self.ngram)


def enumerate_full_text(
    node: TextQuery,
    *,
    source: FullTextSource,
    deadline: float | None = None,
    with_scores: bool = False,
) -> FullTextResult:
    """Every UID that matches ``node``, ranked; ``with_scores`` also keeps
    what decided each rank (``FullTextResult.scores``), for explaining a
    ranking: an ordinary search does not hold it."""
    if not isinstance(node, Term | Phrase | Not | All | AnyOf):
        raise ValueError("node must be a text query")
    run = _Run(source, deadline)
    try:
        rows = run.evaluate(node)
        if not rows:
            return FullTextResult(complete=True)
        # The rank depends on every positive leaf, including those an empty
        # intersection skipped.
        leaves = positive_leaves(node)
        for leaf in leaves:
            run.leaf(leaf)
    except _Stop as stop:
        return FullTextResult(complete=False, reason=stop.reason)
    ranks, scores = run.ranks(rows, leaves, with_scores=with_scores)
    return FullTextResult(complete=True, ranks=ranks, scores=scores)


class _Run:
    def __init__(self, source: FullTextSource, deadline: float | None) -> None:
        self.source = source
        self.deadline = deadline
        self.memo: dict[Leaf, _LeafHits] = {}

    def check_deadline(self) -> None:
        if self.deadline is not None and _clock() > self.deadline:
            raise _Stop(LANCE_TIMEOUT)

    def call_all(self, calls: Sequence[LeafCall]) -> dict[str, float]:
        scores: dict[str, float] = {}
        for call in calls:
            self.check_deadline()
            found, unlimited = call()
            if not unlimited:
                raise _Stop(INCOMPLETE)
            for uid, score in found.items():
                if uid not in scores or score > scores[uid]:
                    scores[uid] = score
        self.check_deadline()
        return scores

    def leaf(self, leaf: Leaf) -> _LeafHits:
        hits = self.memo.get(leaf)
        if hits is None:
            hits = self.memo[leaf] = self._ask(leaf)
        return hits

    def _ask(self, leaf: Leaf) -> _LeafHits:
        icu = self.call_all(self.source.icu_calls(leaf))
        if len(leaf.text) == 1:
            return _LeafHits(icu, {})
        candidates = self.call_all(self.source.ngram_calls(leaf))
        unread = [uid for uid in candidates if uid not in icu]
        confirmed: dict[str, float] = {}
        for start in range(0, len(unread), ROW_BATCH):
            self.check_deadline()
            batch = unread[start : start + ROW_BATCH]
            for uid, (title, description) in self.source.read_title_description(batch):
                if leaf.text in title or leaf.text in description:
                    confirmed[uid] = candidates[uid]
        self.check_deadline()
        return _LeafHits(icu, confirmed)

    def evaluate(self, node: TextQuery) -> set[str]:
        if isinstance(node, Term | Phrase):
            return self.leaf(node).rows()
        if isinstance(node, AnyOf):
            result: set[str] = set()
            for child in node.nodes:
                result |= self.evaluate(child)
            return result
        if isinstance(node, All):
            return self._evaluate_all(node)
        raise ValueError("a negation stands only in an AND")

    def _evaluate_all(self, node: All) -> set[str]:
        result: set[str] | None = None
        for child in node.nodes:
            if isinstance(child, Not):
                continue
            rows = self.evaluate(child)
            result = rows if result is None else result & rows
            if not result:
                return set()
        assert result is not None  # an All has a positive child
        for child in node.nodes:
            if isinstance(child, Not):
                result -= self.leaf(child.node).rows()
        return result

    def ranks(
        self, rows: set[str], leaves: list[Leaf], *, with_scores: bool = False
    ) -> tuple[dict[str, int], dict[str, KeywordScore]]:
        scores: dict[str, KeywordScore] = {}

        def key(uid: str) -> tuple[int, float, int, float, str]:
            icu_scores = [
                self.memo[leaf].icu[uid]
                for leaf in leaves
                if uid in self.memo[leaf].icu
            ]
            ngram_scores = [
                self.memo[leaf].ngram[uid]
                for leaf in leaves
                if uid in self.memo[leaf].ngram
            ]
            # BM25 and the ngram score are on different scales: they are
            # never compared with each other.
            score = (
                len(icu_scores),
                max(icu_scores, default=0.0),
                len(ngram_scores),
                max(ngram_scores, default=0.0),
            )
            if with_scores:
                scores[uid] = score
            return (-score[0], -score[1], -score[2], -score[3], uid)

        ordered = sorted(rows, key=key)
        return {uid: rank for rank, uid in enumerate(ordered, start=1)}, scores
