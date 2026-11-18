"""The worker's seams to vector search, with real Plone content.

The vectorize module is a stand-in here (tests/vectorize_stand_in.py): these
tests check what the Plone session hands to it and what it does with the
answer, not the embedding.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from tests.plone.test_worker_plone import backend  # noqa: F401
from tests.plone.test_worker_plone import portal  # noqa: F401
from tests.plone.test_worker_plone import worker  # noqa: F401
from tests.vectorize_stand_in import StandIn

from collective.lancedb.indexing import plone as plone_session
from collective.lancedb.indexing.worker import IndexWorker
from plone import api

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def vectorize(monkeypatch: pytest.MonkeyPatch) -> StandIn:
    stand_in = StandIn()
    monkeypatch.setattr(plone_session, "_vectorize", lambda: stand_in)
    return stand_in


def test_after_apply_gets_the_site_and_the_written_document(
    portal: Any,  # noqa: F811
    worker: IndexWorker,  # noqa: F811
    vectorize: StandIn,
) -> None:
    document = api.content.create(container=portal, type="Document", id="doc")
    uid = document.UID()
    transaction.commit()
    assert worker.tick()
    ((site, _batch, result),) = [
        call for call in vectorize.applied if any(r.uid == uid for r in call[1].upserts)
    ]
    assert site.getPhysicalPath() == portal.getPhysicalPath()
    assert result.rows_written >= 1
