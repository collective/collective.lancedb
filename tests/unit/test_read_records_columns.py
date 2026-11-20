"""read_records(with_body=False) does not touch the text of the rows."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from tests.versions import TEST_VERSION

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import SOURCE_COLUMNS
from collective.lancedb.backend.rows import STATE_ONLY_COLUMNS
from collective.lancedb.backend.rows import TEXT_COLUMNS
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

SITE = "/site"
TABLE = documents_table_name(SITE)


class NoText(dict):  # type: ignore[type-arg]
    """A row whose text cannot be read."""

    def __getitem__(self, key: str) -> Any:
        if key in TEXT_COLUMNS:
            raise AssertionError(f"the column {key} was read")
        return super().__getitem__(key)


def test_text_columns_are_named_once() -> None:
    assert TEXT_COLUMNS == ("title", "description", "body")
    assert set(STATE_ONLY_COLUMNS) == set(SOURCE_COLUMNS) - set(TEXT_COLUMNS)
    # The same order as the schema, so that a read asks for them as stored.
    assert list(STATE_ONLY_COLUMNS) == [
        name for name in SOURCE_COLUMNS if name not in TEXT_COLUMNS
    ]


def test_fake_does_not_read_text_without_body() -> None:
    backend = FakeBackend()
    backend.ensure_table(TABLE)
    backend.apply(
        TABLE,
        WriteBatch(
            upserts=tuple(
                DocumentRecord(
                    SITE,
                    uid,
                    "0000000000000001",
                    "title",
                    "about",
                    "body",
                    FilterColumns(("Anonymous",), None, None),
                    body_version=TEST_VERSION,
                    body_contract=BODY_CONTRACT,
                )
                for uid in ("a", "b")
            ),
            indexed_at=datetime(2026, 4, 11, tzinfo=UTC),
        ),
    )
    state = backend._tables[TABLE]
    state.rows = [NoText(row) for row in state.rows]
    records = backend.read_records(TABLE, SITE, limit=10, with_body=False)
    assert [(r.uid, r.title, r.description, r.body) for r in records] == [
        ("a", "", None, ""),
        ("b", "", None, ""),
    ]
    # With the text, the same rows cannot be read: the check above is real.
    with pytest.raises(AssertionError):
        backend.read_records(TABLE, SITE, limit=10)


def test_the_text_is_read_unless_asked_not_to() -> None:
    # Callers written before the argument existed (the rebuild's copy) keep
    # getting the text, from the contract and from every backend.
    import inspect

    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.interfaces import LanceBackend
    from collective.lancedb.backend.readonly import ReadOnlyBackend

    for owner in (LanceBackend, FakeBackend, EmbeddedBackend, ReadOnlyBackend):
        parameter = inspect.signature(owner.read_records).parameters["with_body"]
        assert parameter.default is True, owner.__name__
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
