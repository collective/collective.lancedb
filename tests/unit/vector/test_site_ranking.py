"""The parts of rank_candidates the site search adds: the whole fused
ranking, a keyword answer read before, and errors that are not turned
into a refusal."""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from tests.unit.vector.test_ranked_hits import BODIES
from tests.unit.vector.test_ranked_hits import CHUNKS
from tests.unit.vector.test_ranked_hits import DOCUMENTS
from tests.unit.vector.test_ranked_hits import GEN
from tests.unit.vector.test_ranked_hits import PUBLIC
from tests.unit.vector.test_ranked_hits import SITE
from tests.unit.vector.test_ranked_hits import TOKENS
from tests.unit.vector.test_ranked_hits import World
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.records import ChunkRow
from collective.lancedb.backend.records import ChunkSet
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.authorizer import FinalAuthorizer
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.security.current import VersionsUnreadable
from collective.lancedb.text.ast import Term
from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.vector.service import DEPTH
from collective.lancedb.vector.service import RankedHits
from collective.lancedb.vector.service import RankingRefused
from collective.lancedb.vector.service import rank_candidates


def rank(world: World, current: Any = EVERY_UID, **kw: Any) -> RankedHits:
    return rank_candidates(
        world.backend,
        kw.pop("authorizer", FinalAuthorizer(world.catalog)),
        documents=DOCUMENTS,
        chunks=CHUNKS,
        site_id=SITE,
        current=current,
        tokens=TOKENS,
        mode="hybrid",
        node=Term("search"),
        filters={},
        provider=world.model,
        **kw,
    )


def uids(ranked: RankedHits) -> list[str]:
    return [hit.uid for hit in ranked.hits]


def rows(world: World, names: Sequence[str]) -> None:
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
                for uid in names
            ),
            indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
        ),
    )


def disjoint_sides() -> tuple[World, list[str], list[str]]:
    """101 documents only the words find, 101 only the meaning finds."""
    words = [f"k{number:03d}" for number in range(DEPTH)]
    meaning = [f"v{number:03d}" for number in range(DEPTH)]
    world = World({uid: f"search {uid}" for uid in meaning})
    rows(world, words)
    world.backend.script_matches(DOCUMENTS, words)
    return world, words, meaning


def test_default_cuts_the_fused_ranking_at_the_depth() -> None:
    world, _, _ = disjoint_sides()
    assert len(rank(world).hits) == DEPTH


def test_uncut_ranking_keeps_both_sides_whole() -> None:
    world, words, meaning = disjoint_sides()
    ranked = rank(world, cut=False)
    assert len(ranked.hits) == 2 * DEPTH
    assert set(uids(ranked)) == {*words, *meaning}


def test_keyword_answer_read_before_is_used_as_it_is() -> None:
    world = World(BODIES)
    given = FullTextResult(complete=True, ranks={"index": 1, "secret": 2})
    ranked = rank(world, keyword_result=given)
    # The backend's full-text search is not asked again.
    assert world.backend.match_calls == []
    assert uids(ranked)[0] == "index"
    assert "secret" in uids(ranked)


class Unreadable(Mapping[str, int]):
    """A version store whose buckets cannot be loaded."""

    def __getitem__(self, key: str) -> int:
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> int:  # type: ignore[override]
        raise OSError("bucket lost")

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def test_unreadable_versions_are_not_turned_into_a_refusal() -> None:
    # Raised by current.accepts inside the collection of the vector side:
    # the caller must tell it from an unavailable vector search.
    world = World(BODIES)
    unreadable = CurrentVersions(Unreadable(), BODY_CONTRACT)
    given = FullTextResult(complete=True, ranks={"index": 1})
    with pytest.raises(VersionsUnreadable):
        rank(world, current=unreadable, keyword_result=given)


class BrokenAuthorizer:
    def authorize(self, uids: Sequence[str], *, filters: Any) -> list[Any]:
        raise BackendUnavailable("raised while authorizing")


def test_authorization_error_is_not_a_backend_refusal() -> None:
    # Even a BackendError: only the backend's own calls become a reason.
    world = World(BODIES)
    with pytest.raises(BackendUnavailable):
        rank(world, authorizer=BrokenAuthorizer())


def test_backend_error_of_the_vector_side_is_still_a_refusal() -> None:
    world = World(BODIES)

    def broken(*args: Any, **kw: Any) -> Any:
        raise BackendUnavailable("the directory is gone")

    world.backend.search_vector = broken  # type: ignore[method-assign]
    given = FullTextResult(complete=True, ranks={"index": 1})
    with pytest.raises(RankingRefused):
        rank(world, keyword_result=given)


def test_current_chunk_ranks_a_document_with_a_stale_one() -> None:
    # Unchanged by the site search: a stale chunk is no candidate.
    world = World({"doc": "fruit"})
    world.backend.replace_chunk_sets(
        CHUNKS,
        DOCUMENTS,
        [
            ChunkSet(
                "doc",
                GEN,
                (
                    ChunkRow(
                        "doc",
                        GEN,
                        0,
                        0,
                        6,
                        world.model.embed_passages(["search"])[0],
                        PUBLIC,
                        body_version=TEST_VERSION + 1,
                        body_contract=BODY_CONTRACT,
                    ),
                ),
            )
        ],
    )
    given = FullTextResult(complete=True, ranks={})
    assert uids(rank(world, keyword_result=given)) == []
