"""The contract tests: the same tests against every backend.

``harness`` is parametrized over the backends. Tests call only the
contract's methods on ``harness.backend``; the harness's own helpers build
records and set up states the contract cannot produce (a duplicated uid, a
table with other columns).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest
from tests.versions import ANY_ROW
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.interfaces import LanceBackend
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT

#: Not a fixed point of the table-name sanitizing (see backend.schema).
SITE = "/sites/My-Site"
NOW = datetime(2026, 4, 11, 12, 0, tzinfo=UTC)


def gen(number: int) -> str:
    return f"{number:016x}"


@dataclass
class Harness:
    backend: LanceBackend
    table: TableName
    site_id: str = SITE
    now: datetime = NOW
    _raw: Any = field(default=None, repr=False)
    _foreign: Any = field(default=None, repr=False)
    _reader: Any = field(default=None, repr=False)
    _script: Any = field(default=None, repr=False)

    def reader(self) -> LanceBackend:
        """A read-only backend on the same tables (another process)."""
        reader: LanceBackend = self._reader()
        return reader

    @staticmethod
    def gen(number: int) -> str:
        return gen(number)

    def record(
        self,
        uid: str,
        generation: int = 1,
        *,
        title: str = "Title",
        description: str | None = "Description",
        body: str = "Body text",
        acl: tuple[str, ...] = ("Anonymous",),
        effective: datetime | None = None,
        expires: datetime | None = None,
        site_id: str | None = None,
    ) -> DocumentRecord:
        return DocumentRecord(
            site_id=site_id or self.site_id,
            uid=uid,
            generation=gen(generation),
            title=title,
            description=description,
            body=body,
            filters=FilterColumns(acl, effective, expires),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )

    #: Takes the records' version as current for every uid.
    current = EVERY_UID

    def tombstone(self, uid: str, generation: int = 1) -> Tombstone:
        return Tombstone(self.site_id, uid, gen(generation))

    def filters(
        self,
        uid: str,
        generation: int = 1,
        *,
        acl: tuple[str, ...] = ("Anonymous",),
        effective: datetime | None = None,
        expires: datetime | None = None,
    ) -> FilterUpdate:
        return FilterUpdate(
            self.site_id, uid, gen(generation), FilterColumns(acl, effective, expires)
        )

    def write(self, *items: Any, indexed_at: datetime = NOW) -> Any:
        return self.backend.apply(
            self.table,
            WriteBatch(
                upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
                deletes=tuple(i for i in items if isinstance(i, Tombstone)),
                filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
                indexed_at=indexed_at,
            ),
        )

    def texts(self, *uids: str) -> dict[str, Any]:
        """The text of ``uids``, without ACL or date filters."""
        from collective.lancedb.backend.predicate import ANY_TIME
        from collective.lancedb.backend.predicate import UNRESTRICTED
        from collective.lancedb.backend.predicate import Predicate

        predicate = Predicate(
            site_id=self.site_id, acl=UNRESTRICTED, dates=ANY_TIME, uids=uids
        )
        texts: dict[str, Any] = self.backend.fetch_texts(
            self.table, predicate, current=ANY_ROW
        )
        return texts

    def fail_once_at(self, point: str) -> None:
        """Stop the next write once at ``point`` ("repair_delete": after the
        repaired rows were added, before the copies are deleted;
        "after_repair_delete": after the delete)."""
        self.backend._fail_once.add(point)  # type: ignore[attr-defined]

    def add_raw_duplicate(self, record: DocumentRecord) -> None:
        """Add a row for ``record`` beside any row of the same uid.

        The row is written as another process would write it, so the backend
        sees it after a refresh, like any reader.
        """
        self._raw(self.table, document_row(record, NOW))
        self.backend.refresh(self.table)

    def script_matches(self, *uids: str) -> None:
        """Make the word of ``WORD`` match these uids, in this order.

        The real backend matches it through its full-text index, so the
        rows must carry it in their body (``record(body=WORD)``); the fake
        backend matches the uids it is given.
        """
        self._script(self.table, uids)

    def create_foreign_table(self, table: TableName) -> None:
        """Create ``table`` with columns other than the documents schema."""
        self._foreign(table)


def _fake(tmp_path: Any) -> Iterator[Harness]:
    backend = FakeBackend()
    table = documents_table_name(SITE)
    backend.ensure_table(table)
    yield Harness(
        backend=backend,
        table=table,
        _raw=backend._add_raw_row,
        _foreign=backend._create_foreign_table,
        _reader=lambda: FakeBackend(read_only=True, source=backend),
        _script=backend.script_matches,
    )


def _embedded(tmp_path: Any) -> Iterator[Harness]:
    import lancedb
    import pyarrow as pa

    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.readonly import ReadOnlyBackend
    from collective.lancedb.backend.schema import table_schema

    uri = tmp_path / "lancedb"
    backend = EmbeddedBackend(uri)
    table = documents_table_name(SITE)
    backend.ensure_table(table)

    def add_raw(name: TableName, row: dict[str, Any]) -> None:
        # Another connection, as another process would write.
        other = lancedb.connect(str(uri)).open_table(name)
        other.add(pa.Table.from_pylist([row], schema=table_schema()))

    def foreign(name: TableName) -> None:
        lancedb.connect(str(uri)).create_table(
            name, schema=pa.schema([("other", pa.int64())])
        )

    yield Harness(
        backend=backend,
        table=table,
        _raw=add_raw,
        _foreign=foreign,
        _reader=lambda: ReadOnlyBackend(uri),
        _script=lambda table, uids: None,
    )
    backend.close()


BACKENDS = {"fake": _fake, "embedded": _embedded}


@pytest.fixture(
    params=[
        pytest.param("fake"),
        pytest.param("embedded", marks=pytest.mark.lancedb),
    ]
)
def harness(request: pytest.FixtureRequest, tmp_path: Any) -> Iterator[Harness]:
    yield from BACKENDS[request.param](tmp_path)
