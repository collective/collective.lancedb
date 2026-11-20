"""Body versions for tests that write rows themselves (spec 11).

A search uses a row only when it carries the document's current body
version and contract number. Tests that write rows without going through
the edit and the worker give them ``TEST_VERSION`` and match with
``EVERY_UID``, which takes that version as current for every uid. Tests
on a Plone site use ``stamped``, which gives a record the version the
site's outbox holds for its uid.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from collections.abc import Mapping
from typing import Any

from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.security.current import CurrentVersions

TEST_VERSION = 1


class _Every(Mapping[str, int]):
    """The same version for every uid."""

    def __init__(self, version: int) -> None:
        self._version = version

    def __getitem__(self, key: str) -> int:
        return self._version

    def get(self, key: str, default: Any = None) -> int:  # type: ignore[override]
        return self._version

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


#: Takes ``TEST_VERSION`` as the current version of every uid.
EVERY_UID = CurrentVersions(versions=_Every(TEST_VERSION), contract=BODY_CONTRACT)


def versioned(record: Any, version: int = TEST_VERSION) -> Any:
    """``record`` with ``version`` and this code's contract number."""
    return dataclasses.replace(
        record, body_version=version, body_contract=BODY_CONTRACT
    )


def stamped(portal: Any, record: Any) -> Any:
    """``record`` with the version the site holds for its uid; one is made
    (in the current transaction) when the uid has none."""
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.versions import new_body_version

    versions = get_outbox(portal).body_versions
    found = versions.get(record.uid)
    if found is None:
        found = versions[record.uid] = new_body_version()
    return versioned(record, int(found))


class _AnyRow(CurrentVersions):
    """Accepts every row: for tests that look at what is stored, not at
    what a search may use."""

    def accepts(self, uid: str, version: int | None, contract: int | None) -> bool:
        return True


#: Accepts every row (tests that read what is stored).
ANY_ROW = _AnyRow(versions={}, contract=BODY_CONTRACT)


def body_unsettled(outbox: Any, uids: Iterator[str] | list[str]) -> frozenset[str]:
    """The uids whose body work has not succeeded: dead body work, or
    pending upserts or deletes (also those waiting to be retried)."""
    from collective.lancedb.indexing.outbox import BODY_KINDS

    return frozenset(
        uid
        for uid in uids
        if uid in outbox.dead_by_uid
        or any(record["kind"] in BODY_KINDS for _, record in outbox._records_of(uid))
    )
