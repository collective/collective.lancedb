"""A worker whose code is behind the site's contract does nothing there.

The site's extraction contract number is raised by an upgrade step when
rows extracted before may no longer be shown. A worker still running the
code of before would extract by the old contract: it leaves the site
alone altogether, not only its ordinary writes (spec 11 4.8, W-10). The
site's work waits for a worker with the current code.
"""

from __future__ import annotations

import pytest
import transaction

from collective.lancedb.indexing import versions
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.maintenance import manifest

from .test_body_version_binding import World
from .test_body_version_binding import world  # noqa: F401

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def raise_the_site_contract(world: World) -> int:  # noqa: F811
    transaction.begin()
    outbox = get_outbox(world.portal)
    outbox.required_body_contract = versions.BODY_CONTRACT + 1
    transaction.commit()
    return int(outbox.required_body_contract)


def lance_version(world: World, table: object) -> int:  # noqa: F811
    return int(world.backend.refresh(table))


def pending(world: World) -> int:  # noqa: F811
    transaction.begin()
    return int(get_outbox(world.portal).pending_count())


@pytest.mark.parametrize("work", ["edit", "reset", "request"])
def test_a_worker_behind_the_site_contract_leaves_the_site_alone(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    work: str,
) -> None:
    raise_the_site_contract(world)
    table = world.table
    before = lance_version(world, table)
    transaction.begin()
    if work == "edit":
        world.portal["doc"].title = "Changed"
        world.portal["doc"].reindexObject()
    elif work == "reset":
        manifest.record_restart(world.portal)
    else:
        from collective.lancedb.maintenance import requests

        requests.request(world.portal, "drop_unused", now=0.0)
    transaction.commit()
    waiting = pending(world)
    world.drain()
    assert lance_version(world, table) == before
    assert pending(world) == waiting
    transaction.begin()
    if work == "reset":
        assert manifest.fresh_pending(world.portal)
        # The new table was not made.
        assert not world.backend.table_exists(world.table)
    if work == "request":
        from collective.lancedb.maintenance import requests

        assert "drop_unused" in requests.pending(world.portal)

    # A worker with the site's contract does the work.
    monkeypatch.setattr(versions, "BODY_CONTRACT", versions.BODY_CONTRACT + 1)
    world.set_batch_limit(50)
    world.drain()
    transaction.begin()
    if work == "edit":
        assert pending(world) < waiting
    elif work == "reset":
        assert not manifest.fresh_pending(world.portal)
    else:
        from collective.lancedb.maintenance import requests

        assert "drop_unused" not in requests.pending(world.portal)


def matches(world: World) -> bool:  # noqa: F811
    world.script()
    transaction.begin()
    brains = world.portal.portal_catalog.unrestrictedSearchResults(
        SearchableText="zebra"
    )
    return world.uid in [brain.UID for brain in brains]


def test_readers_take_the_larger_of_the_site_and_code_contracts(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = versions.BODY_CONTRACT
    assert matches(world)
    # (1) New code, the site's number not raised yet: the rows of the
    # older contract are hidden at once.
    monkeypatch.setattr(versions, "BODY_CONTRACT", code + 1)
    assert not matches(world)
    # (2) Back to the old code before the site's number was raised: the
    # rows show again (the limit of the larger-of rule).
    monkeypatch.setattr(versions, "BODY_CONTRACT", code)
    assert matches(world)
    # (3) Once the site's number is raised, readers of the old code hide
    # those rows too.
    raise_the_site_contract(world)
    assert not matches(world)


def test_the_status_page_warns_of_a_site_ahead_of_the_code(
    world: World,  # noqa: F811
) -> None:
    from collective.lancedb.maintenance.status import collect_status

    transaction.begin()
    assert "contract_behind" not in collect_status(world.portal).warnings
    raise_the_site_contract(world)
    transaction.begin()
    assert "contract_behind" in collect_status(world.portal).warnings
