"""The status page's actions that bind the store again (spec 02 7.1 (5)),
through a real HTTP POST: the request aborts, begins and commits on its
own, under the publisher.

From a process whose worker does not write because the directory does not
match the record, the administrator presses the button; the binding
changes, and the worker's next tick writes again.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction

from collective.lancedb.backend import shared
from collective.lancedb.catalog.build_state import NOT_BUILT
from collective.lancedb.catalog.build_state import READY
from collective.lancedb.catalog.build_state import Marker
from collective.lancedb.config import use_settings
from collective.lancedb.indexing import lease
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.store import read_marker
from collective.lancedb.store import write_marker

from .conftest import Site
from .test_store_recovery import World
from .test_store_recovery import stuck  # noqa: F401
from .test_store_recovery import world  # noqa: F401

pytestmark = pytest.mark.plone


def press(site: Site, world: World, action: str, **extra: str) -> Any:  # noqa: F811
    # The page shows the status, which would open this process's backend.
    with use_settings(world.settings), shared.use_backend(world.backend):
        browser = site.post(action, **extra)
    transaction.begin()
    return browser


def test_bind_a_new_store_from_the_page(site: Site, stuck: World) -> None:  # noqa: F811
    before = stuck.binding()
    browser = press(site, stuck, "store_rebind_new", confirm="1")
    assert browser.headers["status"].startswith("200")
    assert "Bind a new store: bound to the store" in browser.contents
    binding = stuck.binding()
    assert binding.store_id != before.store_id
    assert binding.store_id == read_marker(stuck.directory)
    assert binding.store_id in browser.contents
    marker = stuck.build_marker()
    assert isinstance(marker, Marker) and marker.state == NOT_BUILT
    progress = get_outbox(stuck.portal).build_progress()
    assert progress is not None and progress.restart
    # The worker's next tick holds the lease and writes again.
    stuck.worker.tick()
    status = stuck.worker.status()
    assert status.holds_lease
    assert status.blocked_reason is None


def test_adopt_the_directory_from_the_page(site: Site, world: World) -> None:  # noqa: F811
    write_marker(world.directory, "the-copy-to-keep")
    worker = world.restart()
    worker.tick()
    assert worker.status().blocked_reason == "store_id_mismatch"
    browser = press(site, world, "store_adopt", confirm="1")
    assert browser.headers["status"].startswith("200")
    assert "the-copy-to-keep" in browser.contents
    assert world.binding().store_id == "the-copy-to-keep"
    marker = world.build_marker()
    assert isinstance(marker, Marker) and marker.state == READY
    worker.tick()
    assert worker.status().holds_lease


def test_refused_while_another_process_holds_the_lease(
    site: Site,
    stuck: World,  # noqa: F811
) -> None:
    before = stuck.binding()
    lease.acquire(stuck.db, "another-process", now=stuck.clock(), ttl=60)
    transaction.commit()
    browser = press(site, stuck, "store_rebind_new", confirm="1")
    assert browser.headers["status"].startswith("200")
    assert "Bind a new store: refused (another process holds the lease" in (
        browser.contents
    )
    assert stuck.binding() == before
    held = lease.read(stuck.db)
    assert held is not None and held.owner == "another-process"


def test_nothing_happens_without_the_confirmation(
    site: Site,
    stuck: World,  # noqa: F811
) -> None:
    before = stuck.binding()
    browser = press(site, stuck, "store_rebind_new")
    assert "tick the confirmation" in browser.contents
    assert stuck.binding() == before
    assert lease.read(stuck.db) is None


def test_the_buttons_say_what_they_do(site: Site, stuck: World) -> None:  # noqa: F811
    with use_settings(stuck.settings), shared.use_backend(stuck.backend):
        contents = site.status().contents
    assert "every site's index is built again" in contents
    assert "the tables in the directory are used as they are" in contents


def test_conflict_is_refused_and_pressing_again_binds(
    site: Site,
    stuck: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collective.lancedb.indexing import plone as plone_session

    from .test_store_recovery import CommitFailsOnce

    calls: list[str] = []
    real = plone_session.recover_store

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["mode"])
        return real(*args, **kwargs)

    monkeypatch.setattr(plone_session, "recover_store", counted)
    before = stuck.binding()
    with monkeypatch.context() as once:
        # The binding's commit fails once, as when another write came in.
        once.setattr(transaction, "commit", CommitFailsOnce())
        browser = press(site, stuck, "store_rebind_new", confirm="1")
    assert browser.headers["status"].startswith("200")
    assert "refused (another write came in between: press again)" in browser.contents
    # The publisher did not run the request again.
    assert calls == ["new"]
    assert stuck.binding() == before
    held = lease.read(stuck.db)
    assert held is not None and held.owner == stuck.worker.writer_id
    # Pressing again binds.
    browser = press(site, stuck, "store_rebind_new", confirm="1")
    assert "Bind a new store: bound to the store" in browser.contents
    assert calls == ["new", "new"]
    assert stuck.binding().store_id == read_marker(stuck.directory)
    stuck.worker.tick()
    status = stuck.worker.status()
    assert status.holds_lease
    assert status.blocked_reason is None
