"""The search page's hybrid ranking and its explanation on a real LanceDB
directory: the full-text ranks and scores of the real tables, through the
real catalog."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from plone.app.testing import logout

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.search.explain import explain_site_search

from .conftest import Lance
from .hybrid_world import MARKED
from .hybrid_world import World

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.usefixtures("hybrid_login"),
]


@pytest.fixture
def real(
    lance: Lance, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[World]:
    (tmp_path / "db").mkdir()
    backend = EmbeddedBackend(tmp_path / "db")
    lance.entrance.backend = backend  # type: ignore[assignment]
    world = World(lance, monkeypatch)
    backend.ensure_table(world.vector.documents)
    try:
        yield world
    finally:
        backend.close()


def test_real_tables_rank_and_explain_what_the_user_may_see(real: World) -> None:
    real.add(
        {
            "words": "search search search",
            "some": "search results here",
            "meaning": "results here only",
        }
    )
    # Private, and nearest of all; its rows still say Anonymous, so LanceDB
    # returns it to both sides as a candidate.
    real.add({"secret": "search search search search"}, publish=False)
    real.embed()
    logout()
    found = real.search()
    assert "secret" not in found
    assert {"words", "some"} <= set(found)
    result = explain_site_search(real.portal, {"SearchableText": MARKED})
    assert result.mode == "hybrid"
    names = {uid: name for name, uid in real.uids.items()}
    items = {names[item.uid]: item for item in result.items}
    assert list(items) == found
    # The ranks are counted among what the user was given: the secret
    # document, first by the words, takes no rank.
    keyword = sorted(
        (item for item in items.values() if item.keyword_rank is not None),
        key=lambda item: item.keyword_rank,
    )
    assert [item.keyword_rank for item in keyword] == list(range(1, len(keyword) + 1))
    # The real full-text search tells what decided each rank.
    words = items["words"].keyword_score
    assert words is not None and words[0] == 1 and words[1] > 0
    assert items["meaning"].keyword_score is None
    assert items["meaning"].vector_distance is not None
