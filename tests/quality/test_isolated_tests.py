"""Tests that leave much memory behind run in a pytest process of their
own: ``make test`` runs the others first, then those marked isolated."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
QUALITY_TEST = (
    "tests/embedded/test_vector_index_real.py"
    "::test_the_index_meets_the_quality_criteria"
)


def _recipe(target: str) -> list[str]:
    match = re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)+)", MAKEFILE, re.M)
    assert match, target
    return [line.strip().lstrip("@") for line in match.group(1).splitlines()]


def _collected(marker: str) -> list[str]:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-m",
            marker,
            QUALITY_TEST.split("::")[0],
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return [line for line in done.stdout.splitlines() if "::" in line]


def test_make_test_runs_the_isolated_tests_in_a_second_process() -> None:
    runs = [line for line in _recipe("test") if "pytest" in line]
    assert runs == [
        "$(BIN)/pytest -m 'not isolated'",
        "$(BIN)/pytest -m isolated",
    ]


def test_the_index_quality_test_is_selected_as_isolated_only() -> None:
    assert _collected("isolated") == [QUALITY_TEST]
    assert QUALITY_TEST not in _collected("not isolated")
    # The rest of the file stays in the first run.
    assert len(_collected("not isolated")) > 1
