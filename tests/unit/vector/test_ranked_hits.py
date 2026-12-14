"""The ranked, authorized hits of vector and hybrid search."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION
from ZODB.POSException import ConflictError

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import MAX_CANDIDATES
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Term
from collective.lancedb.vector.service import DEPTH
from collective.lancedb.vector.service import RankedHits
from collective.lancedb.vector.service import RankingRefused
from collective.lancedb.vector.service import rank_candidates
from collective.lancedb.vector.service import vector_text

SITE = "/site"
GEN = "0000000000000001"
DOCUMENTS = documents_table_name(SITE)
CHUNKS = chunks_table_name(SITE)
TOKENS = Tokens(("Anonymous",))
PUBLIC = FilterColumns(("Anonymous",), None, None)
PRIVATE = FilterColumns(("Manager",), None, None)


class Catalog:
    """Stands in for the restricted catalog: it returns the uids it allows."""

    def __init__(self, allowed: Sequence[str] | None = None) -> None:
        self.allowed = None if allowed is None else set(allowed)
        self.queries: list[dict[str, Any]] = []

    def allow_inactive(self, query: dict[str, Any]) -> bool:
        return True

    def searchResults(self, **query: Any) -> list[Any]:
        self.queries.append(query)
        return [
            SimpleNamespace(UID=uid)
            for uid in query["UID"]
            if self.allowed is None or uid in self.allowed
        ]

    def asked(self) -> int:
        return sum(len(query["UID"]) for query in self.queries)


class World:
    def __init__(self, bodies: dict[str, str], private: Sequence[str] = ()) -> None:
        self.model = FakeEmbeddingProvider(dimension=32, max_tokens=12, prefix_tokens=2)
        self.backend = FakeBackend()
        self.backend.ensure_table(DOCUMENTS)
        self.backend.ensure_chunks_table(CHUNKS, 32)
        filters = {uid: PRIVATE if uid in private else PUBLIC for uid in bodies}
        self.backend.apply(
            DOCUMENTS,
            WriteBatch(
                upserts=tuple(
                    DocumentRecord(
                        SITE,
                        uid,
                        GEN,
                        "t",
                        None,
                        body,
                        filters[uid],
                        body_version=TEST_VERSION,
                        body_contract=BODY_CONTRACT,
                    )
                    for uid, body in bodies.items()
                ),
                indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
            ),
        )
        self.backend.replace_chunk_sets(
            CHUNKS,
            DOCUMENTS,
            [
                ChunkSet(
                    uid,
                    GEN,
                    (
                        ChunkRow(
                            uid,
                            GEN,
                            0,
                            3,
                            3 + len(body),
                            self.model.embed_passages([body])[0],
                            filters[uid],
                            body_version=TEST_VERSION,
                            body_contract=BODY_CONTRACT,
                        ),
                    ),
                )
                for uid, body in bodies.items()
            ],
        )
        self.model.calls.clear()
        self.catalog = Catalog()

    def rank(self, mode: str, node: Any, **filters: Any) -> RankedHits:
        """A hybrid search for the query ``node``; a vector search for the
        sentence ``node`` (a query's words, when a query is given)."""
        return self.rank_with(mode, node, filters=filters)

    def rank_with(
        self, mode: str, node: Any, *, filters: Any = None, **options: Any
    ) -> RankedHits:
        """``rank`` with the options of ``rank_candidates`` (``cut``,
        ``rerank``)."""
        text = None
        if mode == "vector":
            text = node if isinstance(node, str) else vector_text(node)
            node = None
        return rank_candidates(
            self.backend,
            FinalAuthorizer(self.catalog),
            documents=DOCUMENTS,
            chunks=CHUNKS,
            site_id=SITE,
            current=EVERY_UID,
            tokens=TOKENS,
            mode=mode,
            node=node,
            filters=filters or {},
            provider=self.model,
            text=text,
            **options,
        )


BODIES = {
    "fruit": "apples and pears and plums",
    "search": "search results and permissions",
    "index": "the index of the search",
    "secret": "search secrets of the manager",
}


def uids(ranked: RankedHits) -> list[str]:
    return [hit.uid for hit in ranked.hits]


def test_vector_mode_ranks_by_meaning_and_gives_every_span() -> None:
    world = World(BODIES, private=["secret"])
    ranked = world.rank("vector", Term("search"))
    # The document the searcher may not see is filtered in the table.
    assert set(uids(ranked)) == {"fruit", "search", "index"}
    assert uids(ranked)[-1] == "fruit"
    assert set(ranked.spans) == set(uids(ranked))
    assert ranked.spans["index"] == (3, 3 + len(BODIES["index"]))
    assert not ranked.truncated
    # The query was embedded once, as a query.
    assert world.model.calls == [("query", ("search",))]


def test_hybrid_puts_documents_of_both_sides_first() -> None:
    world = World(BODIES)
    world.backend.script_matches(DOCUMENTS, ["index", "secret"])
    ranked = world.rank("hybrid", All((Term("search"), Term("index"))))
    assert uids(ranked)[0] == "index"
    assert set(uids(ranked)) == set(BODIES)
    # A span only for hits that the keyword side did not find: those get
    # their snippet from the words.
    assert set(ranked.spans) == {"fruit", "search"}
    assert world.model.calls == [("query", ("search index",))]
    (call,) = world.backend.match_calls
    assert call[0] == DOCUMENTS
    assert (call[1].acl, call[1].uids) == (TOKENS, None)


def test_empty_vector_side_keeps_keyword_order() -> None:
    world = World({"a": "one", "b": "two", "c": "three"})
    world.backend.delete_chunks(CHUNKS, ["a", "b", "c"])
    world.backend.script_matches(DOCUMENTS, ["c", "a", "b"])
    ranked = world.rank("hybrid", Term("x"))
    assert uids(ranked) == ["c", "a", "b"]
    assert dict(ranked.spans) == {}
    assert not ranked.truncated


def test_final_authorization_applies_to_both_sides() -> None:
    world = World(BODIES)
    world.backend.script_matches(DOCUMENTS, ["index", "secret", "search"])
    world.catalog.allowed = {"index", "fruit"}
    for mode in ("vector", "hybrid"):
        assert set(uids(world.rank(mode, Term("search")))) == {"index", "fruit"}


def test_filters_reach_the_final_authorization_of_both_sides() -> None:
    world = World(BODIES)
    world.backend.script_matches(DOCUMENTS, ["index"])
    world.rank("hybrid", Term("search"), portal_type="Document")
    assert len(world.catalog.queries) == 2
    assert all(query["portal_type"] == "Document" for query in world.catalog.queries)


def test_vector_unavailable_fails_whole_hybrid() -> None:
    world = World(BODIES)
    world.backend.script_matches(DOCUMENTS, ["index"])
    world.backend.drop_table(CHUNKS)
    # The keyword side could answer; a hybrid answer without the vector
    # side would be a keyword answer under another name.
    for mode in ("vector", "hybrid"):
        with pytest.raises(RankingRefused) as refused:
            world.rank(mode, Term("search"))
        assert refused.value.reason == reasons.LANCE_UNAVAILABLE


def test_incomplete_keyword_side_fails_hybrid() -> None:
    world = World(BODIES)
    world.backend.script_matches(DOCUMENTS, [], reason=reasons.LANCE_TIMEOUT)
    with pytest.raises(RankingRefused) as refused:
        world.rank("hybrid", Term("search"))
    assert refused.value.reason == reasons.LANCE_TIMEOUT
    # The same site still answers a vector search.
    assert uids(world.rank("vector", Term("search")))


def test_negation_is_unsupported_in_hybrid() -> None:
    world = World(BODIES)
    node = All((Term("search"), Not(Term("secret"))))
    with pytest.raises(RankingRefused) as refused:
        world.rank("hybrid", node)
    assert refused.value.reason == reasons.UNSUPPORTED_SYNTAX
    # Refused before anything is embedded or read.
    assert world.model.calls == []
    assert world.backend.match_calls == []


@pytest.mark.parametrize(
    "text", ["search NOT secret", "is this not a search?", "search -secret", "(search"]
)
def test_vector_search_embeds_the_text_as_it_is(text: str) -> None:
    # A sentence, not a query: no word excludes, no sign is an operator.
    world = World(BODIES)
    assert uids(world.rank("vector", f"  {text} "))
    assert world.model.calls == [("query", (text,))]
    assert world.backend.match_calls == []


def test_each_mode_is_asked_with_its_own_input() -> None:
    world = World(BODIES)
    for mode, node, text in (
        ("vector", Term("search"), None),
        ("hybrid", None, "search"),
    ):
        with pytest.raises(ValueError):
            rank_candidates(
                world.backend,
                FinalAuthorizer(world.catalog),
                documents=DOCUMENTS,
                chunks=CHUNKS,
                site_id=SITE,
                current=EVERY_UID,
                tokens=TOKENS,
                mode=mode,
                node=node,
                filters={},
                provider=world.model,
                text=text,
            )
    assert world.model.calls == []


LONG = "search results " + " ".join(f"w{number}" for number in range(20))
HEAD = "search results " + " ".join(f"w{number}" for number in range(8))


def test_a_query_over_the_token_limit_is_ranked_by_its_beginning() -> None:
    world = World(BODIES)
    long = world.rank("vector", LONG)
    head = world.rank("vector", HEAD)
    assert uids(long) == uids(head)
    assert uids(long)[0] == "search"
    assert world.model.calls[0] == ("query", (LONG,))


def test_a_hybrid_query_over_the_token_limit_is_answered() -> None:
    world = World(BODIES)
    words = All(tuple(Term(word) for word in LONG.split()))
    ranked = world.rank("hybrid", words)
    assert uids(ranked)[0] == "search"


def test_failing_model_is_embedding_unavailable() -> None:
    world = World(BODIES)
    world.model = FakeEmbeddingProvider(dimension=32, fail_on=("search",))
    with pytest.raises(RankingRefused) as refused:
        world.rank("vector", Term("search"))
    assert refused.value.reason == reasons.EMBEDDING_UNAVAILABLE


def test_backend_error_becomes_reason() -> None:
    world = World(BODIES)

    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendUnavailable("the directory is gone")

    world.backend.search_vector = broken  # type: ignore[method-assign]
    with pytest.raises(RankingRefused) as refused:
        world.rank("vector", Term("search"))
    assert refused.value.reason == reasons.LANCE_UNAVAILABLE

    world = World(BODIES)

    def missing(*args: Any, **kw: Any) -> Any:
        raise TableMissing("no documents table")

    world.backend.match_uids = missing  # type: ignore[method-assign]
    with pytest.raises(RankingRefused) as refused:
        world.rank("hybrid", Term("search"))
    assert refused.value.reason == reasons.LANCE_UNAVAILABLE


def test_conflict_error_is_not_swallowed() -> None:
    world = World(BODIES)

    def conflict(*args: Any, **kw: Any) -> Any:
        raise ConflictError()

    world.backend.search_vector = conflict  # type: ignore[method-assign]
    with pytest.raises(ConflictError):
        world.rank("vector", Term("search"))


def test_keyword_side_stops_at_max_candidates_and_reports_truncated() -> None:
    world = World({"seen": "search here"})
    matches = [f"hidden{number:04d}" for number in range(MAX_CANDIDATES + 300)]
    world.backend.script_matches(DOCUMENTS, [*matches, "seen"])
    # The fake only returns scripted uids that have a row.
    world.backend.apply(
        DOCUMENTS,
        WriteBatch(
            upserts=tuple(
                DocumentRecord(
                    SITE,
                    uid,
                    GEN,
                    "t",
                    None,
                    "b",
                    PUBLIC,
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in matches
            ),
            indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
        ),
    )
    world.catalog.allowed = {"seen"}
    ranked = world.rank("hybrid", Term("search"))
    # "seen" is behind 2,300 matches the searcher may not see: the keyword
    # side gave up after 2,000 and says the ranking is not the whole one.
    assert ranked.truncated
    keyword_asked = world.catalog.asked() - 1
    assert keyword_asked == MAX_CANDIDATES
    assert uids(ranked) == ["seen"]  # from the vector side
    assert set(ranked.spans) == {"seen"}


def test_keyword_side_stops_when_it_has_enough() -> None:
    world = World({})
    matches = [f"d{number:04d}" for number in range(450)]
    world.backend.apply(
        DOCUMENTS,
        WriteBatch(
            upserts=tuple(
                DocumentRecord(
                    SITE,
                    uid,
                    GEN,
                    "t",
                    None,
                    "b",
                    PUBLIC,
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in matches
            ),
            indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
        ),
    )
    world.backend.script_matches(DOCUMENTS, matches)
    ranked = world.rank("hybrid", Term("search"))
    assert len(ranked.hits) == DEPTH
    assert uids(ranked) == matches[:DEPTH]
    assert not ranked.truncated
    # One page of 200 candidates was enough for 101 hits.
    assert world.catalog.asked() == 200


def test_unknown_mode_is_refused_by_the_caller_not_here() -> None:
    world = World(BODIES)
    with pytest.raises(ValueError):
        world.rank("keyword", Term("search"))
