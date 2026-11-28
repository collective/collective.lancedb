"""Full-text queries on LanceDB, for the enumeration in ``text.fulltext``.

``LanceFullTextSource`` answers the three questions of the enumeration on one
table handle (one version): the ICU matches of a leaf, its ngram candidates,
and the normalized title and description of candidate rows. Every call is
prefiltered with the filter of ``compile_predicate``, negated leaves
included, and asks for every match: the limit is the number of rows of the
open version plus one, so a result shorter than the limit proves that no
limit cut it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import compile_predicate
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.ast import Leaf
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.fulltext import LeafCall


def _lq() -> Any:
    """``lancedb.query``, imported on use like the rest of LanceDB."""
    import lancedb.query

    return lancedb.query


#: ICU columns and the boost of a match in each. Fixed here, not read from
#: the registry. Phrase queries have no boost in LanceDB, so the weights
#: apply to single-token leaves only.
ICU_COLUMN_BOOSTS: tuple[tuple[str, float], ...] = (
    ("title_icu", 3.0),
    ("description_icu", 2.0),
    ("body_icu", 1.0),
)
NGRAM_COLUMNS: tuple[str, ...] = ("title_ng", "description_ng")
#: The ICU columns share their tokenizer settings; any of them tokenizes.
TOKENIZE_COLUMN = "body_icu"
#: What the row stage reads: never the body.
ROW_STAGE_COLUMNS: tuple[str, ...] = (
    "uid",
    "title_ng",
    "description_ng",
    "body_version",
    "body_contract",
)
#: What a full-text call reads (LanceDB adds ``_score``). The version
#: columns are checked row by row, before rows of one uid are merged.
MATCH_COLUMNS: tuple[str, ...] = ("uid", "body_version", "body_contract")


def icu_query(leaf: Leaf, tokens: int) -> Any:
    """The ICU query of ``leaf``, which the index splits into ``tokens``.

    No token: no query (the leaf matches nothing through ICU). One token of
    a term: a match of that token. Otherwise the tokens must be adjacent.
    A match in any of the columns counts; a phrase does not span columns.
    """
    if tokens == 0:
        return None
    lq = _lq()
    clauses = []
    for column, boost in ICU_COLUMN_BOOSTS:
        if tokens == 1 and not isinstance(leaf, Phrase):
            query = lq.MatchQuery(
                leaf.text, column, boost=boost, operator=lq.FullTextOperator.AND
            )
        else:
            query = lq.PhraseQuery(leaf.text, column, slop=0)
        clauses.append((lq.Occur.SHOULD, query))
    return lq.BooleanQuery(clauses)


def leaf_bigrams(leaf: Leaf) -> list[str]:
    """Every distinct pair of adjacent characters, spaces and symbols
    included, the way the ngram index makes them."""
    text = leaf.text
    return list(dict.fromkeys(text[i : i + 2] for i in range(len(text) - 1)))


def ngram_query(leaf: Leaf) -> Any:
    """Rows whose title or whose description holds every bigram of ``leaf``.

    One match query per bigram, all required (a single match query with the
    AND operator is not used: it returned the union in earlier versions).
    A one-character leaf has no candidates: ``None``.
    """
    bigrams = leaf_bigrams(leaf)
    if not bigrams:
        return None
    lq = _lq()
    per_column = [
        (
            lq.Occur.SHOULD,
            lq.BooleanQuery(
                [(lq.Occur.MUST, lq.MatchQuery(gram, column)) for gram in bigrams]
            ),
        )
        for column in NGRAM_COLUMNS
    ]
    return lq.BooleanQuery(per_column)


class LanceFullTextSource:
    """``FullTextSource`` on one table handle, for one predicate."""

    def __init__(
        self, handle: Any, predicate: Predicate, current: CurrentVersions
    ) -> None:
        self._handle = handle
        self._predicate = predicate
        self._current = current
        self._where = compile_predicate(predicate)
        self.limit = int(handle.count_rows()) + 1

    def _call(self, query: Any) -> LeafCall:
        def call() -> tuple[dict[str, float], bool]:
            result = (
                self._handle.search(query, query_type="fts")
                .where(self._where, prefilter=True)
                .select(list(MATCH_COLUMNS))
                .limit(self.limit)
                .to_arrow()
            )
            scores: dict[str, float] = {}
            accepts = self._current.accepts
            for uid, score, version, contract in zip(
                result["uid"].to_pylist(),
                result["_score"].to_pylist(),
                result["body_version"].to_pylist(),
                result["body_contract"].to_pylist(),
                strict=True,
            ):
                # A row of another body than the current one is no match
                # (see ``security.current``), checked before the rows of a uid merge.
                if not accepts(uid, version, contract):
                    continue
                # A duplicated uid is returned once, with its best score.
                if uid not in scores or score > scores[uid]:
                    scores[uid] = float(score)
            return scores, result.num_rows < self.limit

        return call

    def icu_calls(self, leaf: Leaf) -> Sequence[LeafCall]:
        tokens = list(self._handle.tokenize(leaf.text, column=TOKENIZE_COLUMN))
        query = icu_query(leaf, len(tokens))
        return [] if query is None else [self._call(query)]

    def ngram_calls(self, leaf: Leaf) -> Sequence[LeafCall]:
        query = ngram_query(leaf)
        return [] if query is None else [self._call(query)]

    def read_title_description(
        self, uids: Sequence[str]
    ) -> list[tuple[str, tuple[str, str]]]:
        where = compile_predicate(
            dataclasses.replace(self._predicate, uids=tuple(uids))
        )
        rows = (
            self._handle.search()
            .where(where)
            .select(list(ROW_STAGE_COLUMNS))
            .limit(None)
            .to_list()
        )
        accepts = self._current.accepts
        return [
            (row["uid"], (row["title_ng"] or "", row["description_ng"] or ""))
            for row in rows
            if accepts(row["uid"], row["body_version"], row["body_contract"])
        ]
