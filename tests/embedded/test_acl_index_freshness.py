"""An ACL-only update reaches the filters that use the roles' index at once.

The write keeps merge_insert's default (use_index=True). Some lancedb
versions have been seen elsewhere to leave the label-list index answering
with a rewritten row's old roles; on the pinned version it does not, and
this test fails if an upgrade brings that back.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from tests.versions import ANY_ROW
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.text.syntax import parse_catalog_text

pytestmark = pytest.mark.lancedb

SITE = "/site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 11, 19, tzinfo=UTC)
UIDS = [f"u{n:03d}" for n in range(40)]


def roles(*names: str) -> FilterColumns:
    return FilterColumns(names, None, None)


def matches(backend: EmbeddedBackend, *tokens: str) -> set[str]:
    predicate = Predicate(SITE, Tokens(tokens), ANY_TIME)
    found = backend.match_uids(
        TABLE, predicate, parse_catalog_text("research").node, current=EVERY_UID
    )
    return set(found.ranks)


def readable(backend: EmbeddedBackend, *tokens: str) -> set[str]:
    predicate = Predicate(SITE, Tokens(tokens), ANY_TIME, uids=tuple(UIDS))
    return set(backend.fetch_texts(TABLE, predicate, current=ANY_ROW))


@pytest.fixture
def backend(tmp_path: Path) -> EmbeddedBackend:
    found = EmbeddedBackend(tmp_path / "db")
    found.ensure_table(TABLE)
    records = tuple(
        DocumentRecord(
            SITE,
            uid,
            "0000000000000001",
            f"Research {uid}",
            None,
            "research notes",
            roles("Anonymous"),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        for uid in UIDS
    )
    found.apply(TABLE, WriteBatch(upserts=records, indexed_at=NOW))
    # Every row in the indexes, the roles' label-list index among them.
    found.maintain(TABLE, MaintenancePolicy(retention_seconds=900))
    assert found.unindexed_rows(TABLE) == 0
    names = {config.name for config in found._handle(TABLE).list_indices()}
    assert "allowed_roles_and_users_idx" in names
    yield found
    found.close()


@pytest.mark.parametrize("maintained", [False, True], ids=["unindexed", "indexed"])
def test_roles_taken_away_are_gone_from_the_filters_at_once(
    backend: EmbeddedBackend, maintained: bool
) -> None:
    hidden = set(UIDS[:5])
    updates = tuple(
        FilterUpdate(SITE, uid, "0000000000000002", roles("Manager"))
        for uid in sorted(hidden)
    )
    backend.apply(TABLE, WriteBatch(filter_updates=updates, indexed_at=NOW))
    if maintained:
        backend.maintain(TABLE, MaintenancePolicy(retention_seconds=900))
    visible = set(UIDS) - hidden
    assert matches(backend, "Anonymous") == visible
    assert readable(backend, "Anonymous") == visible
    assert matches(backend, "Manager") == hidden
    assert readable(backend, "Manager") == hidden


@pytest.mark.parametrize("maintained", [False, True], ids=["unindexed", "indexed"])
def test_roles_given_reach_the_filters_at_once(
    backend: EmbeddedBackend, maintained: bool
) -> None:
    given = set(UIDS[:3])
    updates = tuple(
        FilterUpdate(SITE, uid, "0000000000000002", roles("Anonymous", "user:new"))
        for uid in sorted(given)
    )
    backend.apply(TABLE, WriteBatch(filter_updates=updates, indexed_at=NOW))
    if maintained:
        backend.maintain(TABLE, MaintenancePolicy(retention_seconds=900))
    assert matches(backend, "user:new") == given
    assert readable(backend, "user:new") == given


def test_the_roles_filter_reads_the_label_list_index(backend: EmbeddedBackend) -> None:
    # The tests above check the index only while the filter goes through
    # it: if a version stops using it, this says so.
    from collective.lancedb.backend.predicate import compile_predicate

    backend.apply(
        TABLE,
        WriteBatch(
            filter_updates=(
                FilterUpdate(SITE, UIDS[0], "0000000000000002", roles("Manager")),
            ),
            indexed_at=NOW,
        ),
    )
    where = compile_predicate(Predicate(SITE, Tokens(("Anonymous",)), ANY_TIME))
    plan = backend._handle(TABLE).search().where(where).explain_plan(True)
    assert "ScalarIndexQuery" in plan
    assert "allowed_roles_and_users_idx(LabelList)" in plan
