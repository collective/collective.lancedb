"""ACL-only changes are written as filter updates only when the row's text
is known to be current (spec 03, spec 07 W1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.plone import PloneSiteSource
from collective.lancedb.indexing.worker import IndexWorker
from collective.lancedb.site import active_table
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def portal(functional: Any) -> Any:
    login(functional["app"], SITE_OWNER_NAME)
    portal = functional["portal"]
    workflow = portal.portal_workflow
    workflow.setChainForPortalTypes(("Document",), ("simple_publication_workflow",))
    return portal


def row_of(backend: FakeBackend, portal: Any, uid: str) -> dict[str, Any]:
    (row,) = [
        row for row in backend._tables[active_table(portal)].rows if row["uid"] == uid
    ]
    return row


def test_filter_update_is_not_used_when_body_is_unsettled(
    functional: Any, portal: Any, tmp_path: Path
) -> None:
    backend = FakeBackend()
    settings = Settings(role=Role.WRITER, uri=tmp_path / "db", client_home=tmp_path)
    worker = IndexWorker(
        functional["zodbDB"],
        PloneSiteSource(),
        settings,
        backend_for=lambda root: backend,
    )
    document = api.content.create(
        container=portal, type="Document", id="doc", title="Before"
    )
    uid = document.UID()
    transaction.commit()
    worker.tick()
    transaction.begin()
    # The text changes, and writing it fails for good: the job is dead.
    document.title = "After"
    document.reindexObject()
    transaction.commit()
    outbox = get_outbox(portal)
    (work,) = outbox.claim(10, now=10**18)
    assert work.kind == "upsert"
    assert not outbox.retry(work, now=10**18, error="ValueError", max_attempts=1)
    transaction.commit()
    # An ACL-only change now must not widen the ACL of a row with old text.
    api.content.transition(obj=document, transition="publish")
    transaction.commit()
    worker.tick()
    transaction.begin()
    row = row_of(backend, portal, uid)
    assert "Anonymous" in row["allowed_roles_and_users"]
    assert row["title"] == "After"  # the whole row, not a filter update
