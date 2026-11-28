"""A writer that lost its lease cannot put back an older version of a row.

Two independent connections to one directory, as two processes: the old
writer plans its write, pauses before the merge (as a process stopped by
the machine would), the new writer writes a newer generation, then the old
writer goes on. The merge updates a row only with a generation at least as
new as the stored one, and the old writer's item ends as skipped.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest
from tests.versions import ANY_ROW
from tests.versions import TEST_VERSION

from collective.lancedb.backend import embedded
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Outcome
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.indexing.versions import BODY_CONTRACT

pytestmark = pytest.mark.lancedb

SITE = "/site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
ACL = FilterColumns(("group:g",), None, None)


def gen(number: int) -> str:
    return f"{number:016x}"


def record(number: int, body: str) -> DocumentRecord:
    return DocumentRecord(
        SITE,
        "doc",
        gen(number),
        "Research",
        None,
        body,
        ACL,
        body_version=TEST_VERSION,
        body_contract=BODY_CONTRACT,
    )


def upsert(number: int, body: str, when: datetime = NOW) -> WriteBatch:
    return WriteBatch(upserts=(record(number, body),), indexed_at=when)


@dataclass
class Pair:
    directory: Path
    old: EmbeddedBackend
    new: EmbeddedBackend
    closers: list[Callable[[], None]] = field(default_factory=list)
    #: rows_written of the old writer's write in ``staged``.
    old_rows_written: int = -1

    def rows(self) -> list[tuple[str, str, bool]]:
        """Every stored row of the document: (generation, body, deleted)."""
        self.new.refresh(TABLE)
        handle = self.new._handle(TABLE)
        return sorted(
            (str(row["generation"]), str(row["body"]), bool(row["is_deleted"]))
            for row in self.new._rows(handle, "uid = 'doc'")
        )

    def shown(self) -> str | None:
        predicate = Predicate(SITE, Tokens(("group:g",)), ANY_TIME, uids=("doc",))
        texts = self.new.fetch_texts(TABLE, predicate, current=ANY_ROW)
        return texts["doc"].body if "doc" in texts else None

    def add_raw(self, item: DocumentRecord, when: datetime) -> None:
        """A row beside the stored ones, as a duplicate is left."""
        db = lancedb.connect(str(self.directory))
        db.open_table(TABLE).add(
            pa.Table.from_pylist([document_row(item, when)], schema=table_schema())
        )


@pytest.fixture
def pair(tmp_path: Path) -> Iterator[Pair]:
    directory = tmp_path / "db"
    found = Pair(directory, EmbeddedBackend(directory), EmbeddedBackend(directory))
    found.new.ensure_table(TABLE)
    yield found
    found.old.close()
    found.new.close()


def staged(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, stale: WriteBatch, newer: WriteBatch
) -> tuple[Outcome, Outcome]:
    """The old writer plans ``stale`` and pauses; the new writer writes
    ``newer``; the old writer goes on. Their outcomes, old first."""
    planned, resume = threading.Event(), threading.Event()
    real_plan = embedded.plan_batch
    found: dict[str, Any] = {}

    def paused(batch: WriteBatch, current: Any) -> Any:
        plan = real_plan(batch, current)
        if threading.current_thread().name == "old-writer":
            planned.set()
            assert resume.wait(30), "the test did not resume the old writer"
        return plan

    monkeypatch.setattr(embedded, "plan_batch", paused)

    def run_old() -> None:
        try:
            result = pair.old.apply(TABLE, stale)
            found["old"] = result.outcomes["doc"]
            pair.old_rows_written = result.rows_written
        except Exception as exc:  # pragma: no cover - reported below
            found["error"] = exc

    thread = threading.Thread(target=run_old, name="old-writer", daemon=True)
    thread.start()
    try:
        assert planned.wait(30), "the old writer did not reach its plan"
        new_outcome = pair.new.apply(TABLE, newer).outcomes["doc"]
    finally:
        resume.set()
        thread.join(30)
    assert not thread.is_alive()
    assert "error" not in found, found.get("error")
    return found["old"], new_outcome


def test_a_stale_upsert_does_not_put_back_the_older_body(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.new.apply(TABLE, upsert(1, "historical confidential phrase"))
    outcomes = staged(
        pair,
        monkeypatch,
        upsert(2, "historical confidential phrase"),
        upsert(3, "current public summary"),
    )
    assert outcomes == (Outcome.SKIPPED_STALE, Outcome.WRITTEN)
    # Nothing was written: no version to publish, nothing for maintenance.
    assert pair.old_rows_written == 0
    assert pair.rows() == [(gen(3), "current public summary", False)]
    assert pair.shown() == "current public summary"


def test_a_stale_delete_does_not_remove_a_newer_document(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.new.apply(TABLE, upsert(1, "A"))
    stale = WriteBatch(deletes=(Tombstone(SITE, "doc", gen(2)),), indexed_at=NOW)
    outcomes = staged(pair, monkeypatch, stale, upsert(3, "B"))
    assert outcomes == (Outcome.SKIPPED_STALE, Outcome.WRITTEN)
    assert pair.rows() == [(gen(3), "B", False)]


def test_a_stale_upsert_does_not_bring_back_a_deleted_document(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.new.apply(TABLE, upsert(1, "A"))
    newer = WriteBatch(deletes=(Tombstone(SITE, "doc", gen(3)),), indexed_at=NOW)
    outcomes = staged(pair, monkeypatch, upsert(2, "A"), newer)
    assert outcomes == (Outcome.SKIPPED_STALE, Outcome.WRITTEN)
    assert pair.rows() == [(gen(3), "", True)]
    assert pair.shown() is None


def test_a_stale_filter_update_does_not_put_back_the_body_it_read(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.new.apply(TABLE, upsert(1, "A"))
    update = FilterUpdate(SITE, "doc", gen(2), FilterColumns(("group:h",), None, None))
    stale = WriteBatch(filter_updates=(update,), indexed_at=NOW)
    outcomes = staged(pair, monkeypatch, stale, upsert(3, "B"))
    assert outcomes == (Outcome.SKIPPED_STALE, Outcome.WRITTEN)
    assert pair.rows() == [(gen(3), "B", False)]


def test_the_same_generation_is_written_again(pair: Pair) -> None:
    # A tick that aborted after its write writes the same generation again.
    pair.new.apply(TABLE, upsert(3, "first"))
    result = pair.new.apply(TABLE, upsert(3, "again"))
    assert result.outcomes == {"doc": Outcome.WRITTEN}
    assert pair.rows() == [(gen(3), "again", False)]


def test_racing_merges_keep_the_newer_generation(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both writers plan on the same row and merge at once. Whichever
    # commits first, the newer generation stays: the older is written and
    # then replaced, or skipped. Ten rounds: without the guard about half of
    # them end with the older.
    pair.new.apply(TABLE, upsert(1, "A"))
    real_plan = embedded.plan_batch
    for round_ in range(10):
        barrier = threading.Barrier(2)

        def together(batch: WriteBatch, current: Any, barrier: Any = barrier) -> Any:
            plan = real_plan(batch, current)
            barrier.wait(30)
            return plan

        monkeypatch.setattr(embedded, "plan_batch", together)
        base = 10 * (round_ + 1)
        found: dict[str, Any] = {}

        def run(
            name: str, backend: EmbeddedBackend, number: int, found: Any = found
        ) -> None:
            found[name] = backend.apply(TABLE, upsert(number, name)).outcomes["doc"]

        threads = [
            threading.Thread(target=run, args=("older", pair.old, base + 1)),
            threading.Thread(target=run, args=("newer", pair.new, base + 2)),
        ]
        for thread in threads if round_ % 2 else threads[::-1]:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert found["newer"] == Outcome.WRITTEN, round_
        assert found["older"] in {Outcome.WRITTEN, Outcome.SKIPPED_STALE}, round_
        assert pair.rows() == [(gen(base + 2), "newer", False)], round_


@pytest.mark.parametrize(
    "old_clock", [-60, 60], ids=["old-clock-behind", "old-clock-ahead"]
)
def test_a_stale_repair_of_duplicates_does_not_put_back_the_older_body(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, old_clock: int
) -> None:
    # The document has two rows, so both writers take the repair path (an
    # added row, then a delete of the older copies by their time). The old
    # writer's clock may be behind or ahead of the new one's.
    pair.new.apply(TABLE, upsert(1, "A", NOW - timedelta(hours=1)))
    pair.add_raw(record(1, "A copy"), NOW - timedelta(minutes=30))
    stale = upsert(
        2, "historical confidential phrase", NOW + timedelta(seconds=old_clock)
    )
    outcomes = staged(pair, monkeypatch, stale, upsert(3, "current public summary"))
    assert outcomes[1] == Outcome.WRITTEN
    # No older copy is left either: it would still match its old words.
    assert pair.rows() == [(gen(3), "current public summary", False)]
    assert outcomes[0] == Outcome.SKIPPED_STALE
    assert pair.shown() == "current public summary"
