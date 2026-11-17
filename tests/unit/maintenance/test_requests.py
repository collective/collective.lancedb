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
