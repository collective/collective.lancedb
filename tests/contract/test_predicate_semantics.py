from __future__ import annotations

from datetime import timedelta
from typing import Any

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import ActiveAt
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import MaintenancePolicy


def uids(harness: Any, predicate: Predicate, limit: int = 100) -> set[str]:
    page = harness.backend.list_uids(harness.table, predicate, limit=limit)
    assert page.exhausted
    return set(page.uids)


def predicate(harness: Any, acl: Any = UNRESTRICTED, dates: Any = ANY_TIME) -> Any:
    return Predicate(site_id=harness.site_id, acl=acl, dates=dates)


def test_acl_token_filter_returns_exact_rows(harness: Any) -> None:
    harness.write(
        harness.record("u1", acl=("group:staff",)),
        harness.record("u2", acl=("Anonymous", "group:staff")),
        harness.record("u3", acl=("Anonymous",)),
        harness.record("u4", acl=("user:alice",)),
    )
    staff = predicate(harness, Tokens(("group:staff",)))
    assert uids(harness, staff) == {"u1", "u2"}
    either = predicate(harness, Tokens(("user:alice", "Anonymous")))
    assert uids(harness, either) == {"u2", "u3", "u4"}
    assert uids(harness, predicate(harness)) == {"u1", "u2", "u3", "u4"}


def test_date_window_bounds(harness: Any) -> None:
    now = harness.now
    second = timedelta(seconds=1)
    harness.write(
        harness.record("open"),
        harness.record("starts-now", effective=now),
        harness.record("starts-later", effective=now + second),
        harness.record("ends-now", expires=now),
        harness.record("ends-later", expires=now + second),
        harness.record("window", effective=now - second, expires=now + second),
    )
    active = uids(harness, predicate(harness, dates=ActiveAt(now)))
    assert active == {"open", "starts-now", "ends-later", "window"}


def test_other_site_rows_never_match(harness: Any) -> None:
    # A batch names one site, so the other site's row comes separately.
    harness.write(harness.record("mine"))
    harness.write(harness.record("theirs", site_id="/sites/Other"))
    assert uids(harness, predicate(harness)) == {"mine"}


def test_tombstones_never_match(harness: Any) -> None:
    harness.write(harness.record("u1"), harness.tombstone("u2"))
    assert uids(harness, predicate(harness)) == {"u1"}


def test_token_with_quote_and_colon(harness: Any) -> None:
    token = "user:o'brien"
    harness.write(harness.record("u1", acl=(token,)), harness.record("u2"))
    assert uids(harness, predicate(harness, Tokens((token,)))) == {"u1"}


def test_uids_restrict_and_empty_uids_match_nothing(harness: Any) -> None:
    harness.write(harness.record("u1"), harness.record("u2"), harness.record("u'3"))
    base = dict(site_id=harness.site_id, acl=UNRESTRICTED, dates=ANY_TIME)
    assert uids(harness, Predicate(**base, uids=("u2", "u'3"))) == {"u2", "u'3"}
    assert uids(harness, Predicate(**base, uids=())) == set()


def test_acl_change_is_visible_to_prefilter_before_maintain(harness: Any) -> None:
    harness.write(*(harness.record(f"u{n}", acl=("a",)) for n in range(20)))
    harness.backend.maintain(harness.table, MaintenancePolicy(retention_seconds=900))
    harness.write(harness.filters("u3", 2, acl=("b",)))
    assert "u3" not in uids(harness, predicate(harness, Tokens(("a",))))
    assert uids(harness, predicate(harness, Tokens(("b",)))) == {"u3"}


def test_list_uids_reports_exhausted(harness: Any) -> None:
    harness.write(*(harness.record(f"u{n}") for n in range(5)))
    page = harness.backend.list_uids(harness.table, predicate(harness), limit=3)
    assert page.uids == ("u0", "u1", "u2")
    assert not page.exhausted
    page = harness.backend.list_uids(harness.table, predicate(harness), limit=5)
    assert page.exhausted
    assert len(page.uids) == 5
