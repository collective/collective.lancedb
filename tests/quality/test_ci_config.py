"""The CI workflow and the Makefile must describe the same setup."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def makefile_value(name: str) -> str:
    match = re.search(rf"^{re.escape(name)} := (\S+)$", MAKEFILE, re.MULTILINE)
    assert match, name
    return match.group(1)


def test_workflow_uses_the_makefile_ci_image() -> None:
    images = re.findall(r"^\s+image: (\S+)$", WORKFLOW, re.MULTILINE)
    assert images == [makefile_value("CI_IMAGE")]


def test_ci_image_is_pinned_by_digest() -> None:
    assert re.search(r"@sha256:[0-9a-f]{64}$", makefile_value("CI_IMAGE"))


def test_workflow_matrix_lists_the_makefile_series() -> None:
    match = re.search(r"^\s+series: \[(.*)\]$", WORKFLOW, re.MULTILINE)
    assert match
    workflow_series = sorted(s.strip().strip('"') for s in match.group(1).split(","))
    makefile_series = sorted(
        re.findall(r"^PLONE_PATCH_(\S+) :=", MAKEFILE, re.MULTILINE)
    )
    assert workflow_series == makefile_series


def test_actions_are_pinned_by_commit() -> None:
    uses = re.findall(r"uses: (\S+)", WORKFLOW)
    assert uses
    for use in uses:
        assert re.search(r"@[0-9a-f]{40}$", use), use


def test_workflow_steps_only_call_make() -> None:
    runs = re.findall(r"^\s+(?:- )?run: (.*)$", WORKFLOW, re.MULTILINE)
    assert runs
    assert all(re.fullmatch(r"make [a-z-]+", run) for run in runs), runs


def test_artifact_uploads_include_hidden_files() -> None:
    # upload-artifact leaves out hidden directories by default, and the
    # resolved versions live under .series/.
    steps = re.split(r"^\s+- (?=name:|uses:|run:)", WORKFLOW, flags=re.MULTILINE)
    uploads = [step for step in steps if "uses: actions/upload-artifact@" in step]
    assert uploads
    for step in uploads:
        assert re.search(r"^\s+include-hidden-files: true$", step, re.MULTILINE), step
