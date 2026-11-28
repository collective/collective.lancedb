"""Requests for the worker, and their results."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.maintenance import requests
from collective.lancedb.maintenance.manifest import ManifestMissing


def test_request_take_and_result(site: Any) -> None:
    assert requests.take(site) == []
    requests.request(site, "drop_unused", now=20.0)
    requests.request(site, "optimize", now=10.0)
    requests.request(site, "optimize", now=30.0)  # asked again: first time kept
    assert requests.pending(site) == {"optimize": 10.0, "drop_unused": 20.0}
    assert requests.take(site) == ["optimize", "drop_unused"]
    assert requests.pending(site) == {}
    assert requests.take(site) == []
    requests.record_result(site, "optimize", ok=False, detail="merge", now=40.0)
    requests.record_result(site, "drop_unused", ok=True, detail="", now=50.0)
    assert requests.results(site)["optimize"] == {
        "action": "optimize",
        "ok": False,
        "detail": "merge",
        "at": 40.0,
    }
    last = requests.last_result(site)
    assert last is not None and last["action"] == "drop_unused"


def test_values_are_replaced_not_changed_in_place(site: Any) -> None:
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.maintenance.manifest import REQUESTS_KEY

    stored = IAnnotations(site)[REQUESTS_KEY]
    requests.request(site, "optimize", now=1.0)
    first = stored[requests.PENDING]
    requests.request(site, "drop_unused", now=2.0)
    assert stored[requests.PENDING] is not first
    assert first == {"optimize": 1.0}


def test_requests_need_the_mapping(bare_site: Any) -> None:
    with pytest.raises(ManifestMissing):
        requests.request(bare_site, "optimize", now=1.0)
    with pytest.raises(ManifestMissing):
        requests.take(bare_site)


# -- the line shown next to each button -------------------------------------

#: 2026-11-18 12:00:00 UTC.
AT = 1_795_003_200.0


def _result(action: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"action": action, "ok": ok, "detail": detail, "at": AT}


def test_describe_nothing_asked() -> None:
    assert requests.describe("optimize", {"pending": {}, "results": {}}) == ""


def test_describe_waiting_request_shows_seconds() -> None:
    shown = {"pending": {"optimize": 75.4}, "results": {}}
    assert requests.describe("optimize", shown) == (
        "Asked 75 seconds ago; not taken by the indexing worker yet."
    )


def test_waiting_request_comes_before_the_last_result() -> None:
    shown = {
        "pending": {"drop_unused": 3.0},
        "results": {"drop_unused": _result("drop_unused", True, requests.DONE)},
    }
    assert requests.describe("drop_unused", shown).startswith("Asked 3 seconds ago")


@pytest.mark.parametrize(
    ("action", "ok", "detail", "expected"),
    [
        (
            "optimize",
            True,
            requests.SCHEDULED,
            "Last: received and scheduled by the worker (2026-11-18 12:00:00 UTC);"
            " whether it succeeded shows in unindexed_rows, index_segments and"
            " published.",
        ),
        (
            "scan_duplicates",
            True,
            requests.SCHEDULED,
            "Last: received and scheduled by the worker (2026-11-18 12:00:00 UTC);"
            " whether it succeeded shows in worker.last_duplicate_scan.",
        ),
        (
            "drop_unused",
            True,
            requests.DONE,
            "Last: done (2026-11-18 12:00:00 UTC).",
        ),
        (
            "vector_rebuild",
            True,
            requests.SCHEDULED,
            "Last: received; the vectors are built when vector.state is ready and"
            " vector.pending is 0 (look at vector.failed too)"
            " (2026-11-18 12:00:00 UTC).",
        ),
        (
            "vector_rebuild",
            True,
            requests.DONE,
            "Last: the chunks table was emptied; the vectors are built when"
            " vector.state is ready and vector.pending is 0 (look at"
            " vector.failed too) (2026-11-18 12:00:00 UTC).",
        ),
        (
            "vector_rebuild",
            False,
            "embedding_unavailable",
            "Last: failed, embedding_unavailable (2026-11-18 12:00:00 UTC).",
        ),
        (
            "drop_unused",
            False,
            requests.INTERRUPTED,
            "Last: stopped before the end; ask again (2026-11-18 12:00:00 UTC).",
        ),
        (
            "drop_unused",
            False,
            "BackendWriteError",
            "Last: failed, BackendWriteError (2026-11-18 12:00:00 UTC).",
        ),
        (
            "drop_unused",
            False,
            requests.NOT_IN_THIS_VERSION,
            "Last: not run by this version (2026-11-18 12:00:00 UTC).",
        ),
        (
            "drop_unused",
            False,
            requests.UNKNOWN_ACTION,
            "Last: not an action this version knows (2026-11-18 12:00:00 UTC).",
        ),
    ],
)
def test_describe_last_result_in_words(
    action: str, ok: bool, detail: str, expected: str
) -> None:
    from collective.lancedb.maintenance import actions

    shown = {"pending": {}, "results": {action: _result(action, ok, detail)}}
    found = actions.ACTIONS[action]
    assert (
        requests.describe(
            action, shown, outcome_in=found.outcome_in, words=found.result_words
        )
        == expected
    )


def test_scheduled_without_outcome_items_says_received_only() -> None:
    shown = {"pending": {}, "results": {"x": _result("x", True, requests.SCHEDULED)}}
    assert requests.describe("x", shown) == (
        "Last: received and scheduled by the worker (2026-11-18 12:00:00 UTC)."
    )


def test_describe_reads_only_what_it_knows() -> None:
    assert requests.describe("optimize", None) == ""
    assert requests.describe("optimize", {"pending": "x", "results": []}) == ""
