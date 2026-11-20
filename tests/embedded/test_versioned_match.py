"""A full-text match checks each row's version before rows of a uid merge.

Two rows can hold one uid: an older body with its old version beside the
current one. A word only the older body has must not match, and in a
query of several words each word is matched against the current row only
(spec 11, R0; MUST 1 of the shared rule). Real LanceDB: the fake backend
matches scripted uids, not rows.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.security.current import CurrentVersions
from collective.lancedb.text.syntax import parse_catalog_text

pytestmark = pytest.mark.lancedb

SITE = "/plone"
OLD, NEW, CONTRACT = 1, 2, 1
WHEN = __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").UTC)


def record(body: str, version: int, generation: str) -> DocumentRecord:
    return DocumentRecord(
        site_id=SITE,
        uid="u1",
        generation=generation,
        title="Report",
        description=None,
        body=body,
        filters=FilterColumns(("Anonymous",), None, None),
        body_version=version,
        body_contract=CONTRACT,
    )


@pytest.fixture
def table(tmp_path: Path) -> Iterator[tuple[EmbeddedBackend, Any]]:
    backend = EmbeddedBackend(tmp_path / "db")
    name = documents_table_name(SITE)
    backend.ensure_table(name)
    backend.apply(
        name,
        WriteBatch(
            upserts=(record("beta current", NEW, "0" * 15 + "2"),), indexed_at=WHEN
        ),
    )
    # The older body left as a second row of the same uid, as a writer
    # that lost its turn could leave it.
    other = lancedb.connect(str(tmp_path / "db")).open_table(name)
    old = dataclasses.replace(record("alpha secret", OLD, "0" * 15 + "1"))
    other.add(pa.Table.from_pylist([document_row(old, WHEN)], schema=table_schema()))
    backend.refresh(name)
    yield backend, name
    backend.close()


def matches(found: tuple[EmbeddedBackend, Any], text: str, version: int) -> set[str]:
    backend, name = found
    current = CurrentVersions(versions={"u1": version}, contract=CONTRACT)
    node = parse_catalog_text(text).node
    assert node is not None
    result = backend.match_uids(
        name,
        Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
        node,
        current=current,
    )
    assert result.complete
    return set(result.ranks)


def test_a_word_of_the_older_row_does_not_match(table: Any) -> None:
    assert matches(table, "secret", NEW) == set()
    assert matches(table, "beta", NEW) == {"u1"}


def test_each_word_of_an_and_is_matched_on_the_current_row(table: Any) -> None:
    assert matches(table, "secret AND beta", NEW) == set()


def test_a_not_is_not_decided_by_the_older_row(table: Any) -> None:
    assert matches(table, "beta NOT secret", NEW) == {"u1"}


def test_the_older_row_is_used_only_when_its_version_is_current(table: Any) -> None:
    assert matches(table, "secret", OLD) == {"u1"}
    assert matches(table, "beta", OLD) == set()


def test_a_title_word_matches_only_through_a_current_row(table: Any) -> None:
    # Both rows have the title; the current one carries it.
    assert matches(table, "report", NEW) == {"u1"}
    assert matches(table, "report", 99) == set()


class _ConflictAfter(dict[str, int]):
    """A version store whose bucket conflicts after some reads."""

    def __init__(self, after: int, error: BaseException) -> None:
        super().__init__({"u1": NEW})
        self.after = after
        self.error = error

    def get(self, key: str, default: Any = None) -> Any:
        if self.after <= 0:
            raise self.error
        self.after -= 1
        return super().get(key, default)


def test_a_conflict_in_the_version_store_reaches_the_retry(table: Any) -> None:
    from ZODB.POSException import ConflictError

    backend, name = table
    current = CurrentVersions(versions=_ConflictAfter(0, ConflictError()), contract=1)
    node = parse_catalog_text("beta").node
    with pytest.raises(ConflictError):
        backend.match_uids(
            name,
            Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
            node,  # type: ignore[arg-type]
            current=current,
        )


def test_an_unreadable_store_fails_the_match_without_a_partial_answer(
    table: Any,
) -> None:
    from collective.lancedb.backend.errors import BackendError

    backend, name = table
    current = CurrentVersions(versions=_ConflictAfter(0, OSError("lost")), contract=1)
    node = parse_catalog_text("beta").node
    with pytest.raises(BackendError):
        backend.match_uids(
            name,
            Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME),
            node,  # type: ignore[arg-type]
            current=current,
        )
