"""What the distribution files carry, checked without building them."""

from __future__ import annotations

import fnmatch
import re
import subprocess
import tomllib
from pathlib import Path
from pathlib import PurePosixPath

ROOT = Path(__file__).resolve().parents[2]

#: Items of the release specification: the content checks (1 to 7) and the
#: other checks (1 to 12).
SPEC_ITEMS = {"## 1.": list(range(1, 8)), "## 2.": list(range(1, 14))}


def data_files() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "src"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return [name for name in listed if not name.endswith(".py")]


def test_every_non_python_file_under_src_is_packaged() -> None:
    # A file the package data does not cover is missing from the wheel; a
    # missing page template stops Plone from starting.
    with open(ROOT / "pyproject.toml", "rb") as file:
        patterns = tomllib.load(file)["tool"]["setuptools"]["package-data"]["*"]
    found = data_files()
    assert any(name.endswith(".pt") for name in found)
    uncovered = [
        name
        for name in found
        if not any(fnmatch.fnmatch(PurePosixPath(name).name, p) for p in patterns)
    ]
    assert uncovered == []


def test_release_checklist_template_matches_spec_items() -> None:
    text = (ROOT / ".github" / "release-checklist.md").read_text(encoding="utf-8")
    sections = re.split(r"^(?=## )", text, flags=re.MULTILINE)
    for heading, expected in SPEC_ITEMS.items():
        [section] = [s for s in sections if s.startswith(heading)]
        numbers = [int(n) for n in re.findall(r"^- \[ \] (\d+)\. ", section, re.M)]
        assert numbers == expected, heading
