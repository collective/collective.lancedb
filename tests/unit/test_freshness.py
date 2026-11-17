from __future__ import annotations

from collective.lancedb.backend.freshness import FreshnessSettings
from collective.lancedb.backend.freshness import FreshnessTracker
from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.indexing.state import PublishedVersion

TABLE = TableName("documents__t")
T0 = 1_800_000_000.0


class Stub:
    """A backend whose open and latest versions the test sets."""

    def __init__(self, opened: int = 1, latest: int = 1) -> None:
        self.opened = opened
        self.latest = latest
        self.refreshes = 0

    def version(self, table: TableName) -> int:
        return self.opened

    def refresh(self, table: TableName) -> int:
        self.refreshes += 1
        self.opened = self.latest
        return self.opened


def published(version: int, written_at: float, epoch: int = 1) -> PublishedVersion:
    return PublishedVersion(TABLE, version, written_at, epoch)


def test_first_call_refreshes_and_is_current() -> None:
    backend, tracker = Stub(1, 3), FreshnessTracker()
    result = tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    assert (result.opened, result.state, backend.refreshes) == (3, "current", 1)
    assert tracker.report(TABLE) == result


def test_current_reader_does_no_io() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0 + 5)
    assert backend.refreshes == 1


def test_published_ahead_refreshes_at_most_every_min_interval() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    backend.latest = 4
    tracker.ensure_fresh(backend, TABLE, published(4, T0), now=T0 + 0.5)
    assert backend.refreshes == 1  # refreshed just now
    result = tracker.ensure_fresh(backend, TABLE, published(4, T0), now=T0 + 1.5)
    assert (backend.refreshes, result.state) == (2, "current")


def test_refresh_interval_picks_up_unpublished_versions() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    backend.latest = 5
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0 + 29)
    assert backend.refreshes == 1
    result = tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0 + 30)
    assert (backend.refreshes, result.opened) == (2, 5)


def test_epoch_change_refreshes_even_when_numbers_match() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(3, T0, epoch=1), now=T0)
    tracker.ensure_fresh(backend, TABLE, published(3, T0, epoch=2), now=T0 + 0.1)
    assert backend.refreshes == 2


def test_catching_up_then_stale_after_grace() -> None:
    backend = Stub(3, 3)  # never sees version 4
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    first = tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 20)
    assert (first.state, first.behind_since) == ("catching_up", T0 + 10)
    late = tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 131)
    assert late.state == "stale"


def test_later_publishes_do_not_extend_the_grace() -> None:
    backend = Stub(3, 3)  # stuck: the writer keeps publishing
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    result = None
    for step in range(1, 70):
        now = T0 + 2 * step
        result = tracker.ensure_fresh(backend, TABLE, published(3 + step, now), now=now)
    assert result is not None
    assert result.behind_since == T0 + 2
    assert result.state == "stale"


def test_reader_that_progresses_gets_a_new_target() -> None:
    backend = Stub(3, 3)
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 11)
    backend.latest = 4  # reaches 4 while 5 is published
    result = tracker.ensure_fresh(backend, TABLE, published(5, T0 + 200), now=T0 + 201)
    assert (result.opened, result.state) == (4, "catching_up")
    assert result.behind_since == T0 + 200


def test_behind_since_resets_on_epoch_change() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(5, T0), now=T0)  # behind
    # The writer lost versions and wrote again from version 4: the old
    # target says nothing about how long this reader has been behind.
    result = tracker.ensure_fresh(
        backend, TABLE, published(4, T0 + 90, epoch=2), now=T0 + 130
    )
    assert (result.state, result.behind_since) == ("catching_up", T0 + 90)


def test_behind_since_resets_on_table_change() -> None:
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(Stub(3, 3), TABLE, published(5, T0), now=T0)  # behind
    # The site switched to another table: how long the old one was behind
    # says nothing about the new one.
    other = TableName("documents__t_2")
    result = tracker.ensure_fresh(
        Stub(1, 1), other, PublishedVersion(other, 2, T0 + 100, 1), now=T0 + 130
    )
    assert (result.state, result.behind_since) == ("catching_up", T0 + 100)
    assert tracker.report(TABLE) is not None  # the old table keeps its own


def test_lag_seconds_is_measured_from_behind_since() -> None:
    backend, tracker = Stub(3, 3), FreshnessTracker()
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 11)
    # A later publish: the lag still counts from the first version not seen.
    result = tracker.ensure_fresh(backend, TABLE, published(5, T0 + 40), now=T0 + 50)
    assert result.behind_since == T0 + 10
    assert result.lag_seconds == 40


def test_step2_refresh_without_published() -> None:
    backend = Stub(1, 1)
    tracker = FreshnessTracker(FreshnessSettings(refresh_min_interval=1.0))
    tracker.ensure_fresh(backend, TABLE, None, now=T0)
    tracker.ensure_fresh(backend, TABLE, None, now=T0 + 0.5)
    assert backend.refreshes == 1  # nothing published: once a second at most
    result = tracker.ensure_fresh(backend, TABLE, None, now=T0 + 1.5)
    assert backend.refreshes == 2
    assert result.state == "current"


def test_concurrent_callers_share_one_refresh() -> None:
    import threading

    class Slow(Stub):
        def __init__(self) -> None:
            super().__init__(3, 4)
            self.inside = threading.Event()
            self.release = threading.Event()

        def refresh(self, table: TableName) -> int:
            self.inside.set()
            assert self.release.wait(10)
            return super().refresh(table)

    backend, tracker = Slow(), FreshnessTracker()
    backend.release.set()
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0 - 10)
    backend.opened = 3  # version 4 is not seen yet
    backend.refreshes, backend.inside = 0, threading.Event()
    backend.release = threading.Event()
    results: list[int] = []

    def search() -> None:
        found = tracker.ensure_fresh(backend, TABLE, published(4, T0), now=T0)
        results.append(found.opened)

    threads = [threading.Thread(target=search) for _ in range(8)]
    for thread in threads:
        thread.start()
    assert backend.inside.wait(10)
    backend.release.set()
    for thread in threads:
        thread.join(10)
    # One refresh; the callers that waited use the version it reached.
    assert backend.refreshes == 1
    assert results == [4] * 8


def test_back_to_current_after_catching_up_and_clock_restarts() -> None:
    backend = Stub(3, 3)
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    behind = tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 11)
    assert behind.state == "catching_up"
    backend.latest = 4
    caught = tracker.ensure_fresh(backend, TABLE, published(4, T0 + 10), now=T0 + 13)
    assert (caught.state, caught.behind_since, caught.lag_seconds) == (
        "current",
        None,
        None,
    )
    # Behind again much later: the lag counts from the new version only.
    again = tracker.ensure_fresh(backend, TABLE, published(5, T0 + 500), now=T0 + 510)
    assert (again.state, again.behind_since, again.lag_seconds) == (
        "catching_up",
        T0 + 500,
        10,
    )


def test_short_lag_under_continuous_publish_stays_catching_up() -> None:
    backend = Stub(3, 3)
    tracker = FreshnessTracker(FreshnessSettings(stale_grace=120))
    tracker.ensure_fresh(backend, TABLE, published(3, T0), now=T0)
    # The writer publishes every 2 s; the reader reaches each version 3 s
    # after it was written (a refresh at most once a second).
    for step in range(1, 120):
        now = T0 + 2 * step
        backend.latest = 3 + step - 1  # the version published a step ago
        result = tracker.ensure_fresh(backend, TABLE, published(3 + step, now), now=now)
        assert result.state == "catching_up", step
        assert result.lag_seconds is not None and result.lag_seconds <= 2
