"""The keyword search uses only rows of the current body (spec 11, R0).

An edit changes the document's version in its own transaction: from then
until the worker writes the new text, the stored row holds an older body
and no search uses it, by any of its words. When the versions cannot be
read, the search answers nothing rather than a partial result.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction

from .test_body_version_binding import SECRET
from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def found(world: World, text: str) -> list[str]:  # noqa: F811
    world.script()
    transaction.begin()
    brains = world.portal.portal_catalog.unrestrictedSearchResults(SearchableText=text)
    return [brain.UID for brain in brains]


def test_an_edited_document_leaves_the_search_until_written(
    world: World,  # noqa: F811
) -> None:
    assert world.uid in found(world, "zebra")
    world.edit_text("<p>The public plans</p>")
    # Committed, not yet written by the worker.
    assert world.uid not in found(world, SECRET)
    assert world.uid not in found(world, "zebra")
    world.drain()
    assert world.uid in found(world, "zebra")
    if world.kind == "embedded":
        # The fake backend matches scripted uids, whatever the words.
        assert world.uid not in found(world, SECRET)


def test_unreadable_versions_answer_nothing(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.catalog import index
    from collective.lancedb.security.current import CurrentVersions

    class Lost(dict[str, int]):
        def get(self, key: str, default: Any = None) -> Any:
            raise OSError("bucket lost")

    assert world.uid in found(world, "zebra")
    real = index.current_versions

    def lost(site: Any) -> CurrentVersions:
        return CurrentVersions(versions=Lost(), contract=real(site).contract)

    monkeypatch.setattr(index, "current_versions", lost)
    assert found(world, "zebra") == []
    monkeypatch.setattr(index, "current_versions", real)
    assert world.uid in found(world, "zebra")


def test_unreadable_versions_show_no_snippet(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.search import service
    from collective.lancedb.security.current import VersionsUnreadable

    from .test_body_version_binding import OLD
    from .test_body_version_binding import item_of

    assert item_of(world, world.search(OLD))["snippet"] is not None

    def unreadable(site: Any) -> Any:
        raise VersionsUnreadable("lost")

    monkeypatch.setattr(service, "current_versions", unreadable)
    item = item_of(world, world.search(OLD))
    # The match comes from the index; only the text is not shown.
    assert item is not None
    assert item["snippet"] is None


def test_a_conflict_in_the_versions_goes_to_the_retry(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ZODB.POSException import ConflictError

    from collective.lancedb.catalog import index
    from collective.lancedb.security.current import CurrentVersions

    class Conflicting(dict[str, int]):
        def get(self, key: str, default: Any = None) -> Any:
            raise ConflictError()

    real = index.current_versions

    def conflicting(site: Any) -> CurrentVersions:
        return CurrentVersions(versions=Conflicting(), contract=real(site).contract)

    monkeypatch.setattr(index, "current_versions", conflicting)
    world.script()
    transaction.begin()
    with pytest.raises(ConflictError):
        world.portal.portal_catalog.unrestrictedSearchResults(SearchableText="zebra")
