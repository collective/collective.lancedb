"""Which rows a search may use (spec 11, R0).

A row is used only when it carries the document's current body version and
the contract number the readers expect. A missing value on either side
never matches, and a version that cannot be read stops the search.
"""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Mapping

import pytest
from ZODB.POSException import ConflictError

from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.security.current import VersionsUnreadable


class Broken(Mapping[str, int]):
    """A store whose bucket cannot be loaded after some reads."""

    def __init__(self, error: BaseException, after: int = 0) -> None:
        self.error = error
        self.after = after

    def __getitem__(self, key: str) -> int:
        raise KeyError(key)

    def get(self, key: str, default: object = None) -> int:  # type: ignore[override]
        if self.after:
            self.after -= 1
            return 7
        raise self.error

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def current() -> CurrentVersions:
    return CurrentVersions(versions={"a": 7, "b": 8}, contract=2)


def test_the_current_version_and_contract_are_accepted() -> None:
    assert current().accepts("a", 7, 2)


@pytest.mark.parametrize(
    ("uid", "version", "contract"),
    [
        ("a", 8, 2),  # another version
        ("a", 7, 1),  # an older contract
        ("a", 7, 3),  # a newer contract
        ("a", None, 2),  # a row without a version
        ("a", 7, None),  # a row without a contract
        ("c", 7, 2),  # no current version
        ("c", None, 2),  # absent on both sides
    ],
)
def test_anything_else_is_refused(
    uid: str, version: int | None, contract: int | None
) -> None:
    assert not current().accepts(uid, version, contract)


def test_a_store_that_cannot_be_read_stops_the_search() -> None:
    versions = CurrentVersions(versions=Broken(OSError("lost")), contract=2)
    with pytest.raises(VersionsUnreadable):
        versions.accepts("a", 7, 2)


def test_a_store_that_fails_after_some_rows_stops_the_search() -> None:
    versions = CurrentVersions(versions=Broken(OSError("lost"), after=2), contract=2)
    assert versions.accepts("a", 7, 2)
    assert versions.accepts("b", 7, 2)
    with pytest.raises(VersionsUnreadable):
        versions.accepts("c", 7, 2)


def test_a_conflict_goes_to_the_transaction_retry() -> None:
    versions = CurrentVersions(versions=Broken(ConflictError()), contract=2)
    with pytest.raises(ConflictError):
        versions.accepts("a", 7, 2)
