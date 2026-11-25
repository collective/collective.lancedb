from __future__ import annotations

import pytest

from collective.lancedb.compat import VERIFIED_PAIRS
from collective.lancedb.compat import check_installed
from collective.lancedb.compat import classify


@pytest.mark.parametrize(
    ("lancedb", "pylance"), [("0.41.0", "14.0.2"), ("0.41.0", "14.0.3")]
)
def test_verified_pair(lancedb: str, pylance: str) -> None:
    assert (lancedb, pylance) in VERIFIED_PAIRS
    assert classify(lancedb, pylance).status == "verified"


@pytest.mark.parametrize(
    ("lancedb", "pylance"), [("0.41.1", "14.0.2"), ("0.41.0", "14.0.5")]
)
def test_other_patch_in_range_is_unverified(lancedb: str, pylance: str) -> None:
    assert classify(lancedb, pylance).status == "unverified"


@pytest.mark.parametrize(
    ("lancedb", "pylance"),
    [("0.42.0", "14.0.2"), ("0.40.9", "14.0.2"), ("0.41.0", "14.1.0")],
)
def test_other_minor_is_out_of_range(lancedb: str, pylance: str) -> None:
    assert classify(lancedb, pylance).status == "out_of_range"


def test_installed_pair_is_verified() -> None:
    report = check_installed()
    assert (report.lancedb, report.pylance) in VERIFIED_PAIRS
    assert report.status == "verified"
