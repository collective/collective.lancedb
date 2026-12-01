"""The release workflow: started by a version tag; least permissions; the
files built once are the ones smoke-tested, published and released.

The workflow is read as text, the way test_ci_config.py reads ci.yml.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
CI = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")

JOBS = ["guard", "test", "build", "smoke", "publish", "github-release"]


def top_level(name: str, text: str = RELEASE) -> str:
    match = re.search(rf"^{name}:(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, name
    return match.group(1)


def job(name: str) -> str:
    jobs = top_level("jobs")
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", jobs, re.M | re.S)
    assert match, name
    return match.group(1)


def job_names() -> list[str]:
    return re.findall(r"^  ([a-z-]+):$", top_level("jobs"), re.MULTILINE)


def permissions(block: str) -> dict[str, str]:
    match = re.search(r"^    permissions:\n((?:      \S.*\n)+)", block, re.MULTILINE)
    assert match, block[:80]
    return dict(re.findall(r"^      ([a-z-]+): (\S+)", match.group(1), re.MULTILINE))


def needs(block: str) -> list[str]:
    match = re.search(r"^    needs: (.+)$", block, re.MULTILINE)
    assert match
    return [n.strip() for n in match.group(1).strip("[]").split(",")]


def steps(block: str) -> list[str]:
    body = block.split("    steps:\n", 1)[1]
    return re.split(r"^      - ", body, flags=re.MULTILINE)[1:]


def runs(block: str) -> list[str]:
    found = []
    for step in steps(block):
        match = re.search(r"^(?: {8})?run: \|\n((?: {10}.*\n|\n)+)", step, re.MULTILINE)
        if match:
            found.append(re.sub(r"^ {10}", "", match.group(1), flags=re.MULTILINE))
            continue
        match = re.search(r"^(?: {8})?run: (.+)$", step, re.MULTILINE)
        if match:
            found.append(match.group(1))
    return found


def test_the_jobs_in_order() -> None:
    assert job_names() == JOBS
    assert needs(job("test")) == ["guard"]
    assert needs(job("build")) == ["test"]
    assert needs(job("smoke")) == ["build"]
    assert needs(job("publish")) == ["build", "smoke"]
    assert needs(job("github-release")) == ["build", "publish"]


def test_started_by_a_version_tag_only() -> None:
    on = top_level("on")
    assert re.fullmatch(r'\n  push:\n    tags: \["\[0-9\]\*"\]\n\n?', on), on


def test_no_permissions_unless_a_job_names_them() -> None:
    assert re.search(r"^permissions: \{\}$", RELEASE, re.MULTILINE)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("guard", {"contents": "read"}),
        # A called workflow cannot have more than its caller job.
        ("test", {"contents": "read"}),
        ("build", {"contents": "read"}),
        ("smoke", {"contents": "read"}),
        ("publish", {"id-token": "write"}),
        ("github-release", {"contents": "write", "id-token": "write"}),
    ],
)
def test_each_job_has_the_least_permissions(
    name: str, expected: dict[str, str]
) -> None:
    assert permissions(job(name)) == expected


def test_the_test_job_is_the_ci_workflow_as_it_is() -> None:
    # ci.yml runs every series on every event: the call passes nothing.
    block = job("test")
    assert re.search(r"^    uses: \./\.github/workflows/ci\.yml$", block, re.MULTILINE)
    assert not re.search(r"^    with:", block, re.MULTILINE)


def test_publish_runs_in_the_pypi_environment_without_a_checkout() -> None:
    block = job("publish")
    assert re.search(r"^      name: pypi$", block, re.MULTILINE)
    assert "actions/checkout@" not in block
    [publish] = [s for s in steps(block) if "pypa/gh-action-pypi-publish@" in s]
    # Attestations are made (the action's default) and an existing file is
    # refused (skip-existing stays false): the action gets no inputs.
    assert "with:" not in publish


def test_jobs_with_a_token_run_no_code_of_the_repository() -> None:
    assert "actions/checkout@" not in job("github-release")
    assert "make " not in job("publish") + job("github-release")


def test_checkouts_keep_no_credentials() -> None:
    checkouts = re.findall(r"actions/checkout@.*\n((?: {8}.*\n)*)", RELEASE)
    assert len(checkouts) == 3
    for options in checkouts:
        assert "persist-credentials: false" in options
    assert "fetch-depth: 0" in job("guard")


def test_the_jobs_that_build_use_no_cache() -> None:
    assert "actions/cache@" not in RELEASE


@pytest.mark.parametrize("name", ["guard", "build", "smoke"])
def test_jobs_with_a_checkout_only_call_make(name: str) -> None:
    for run in runs(job(name)):
        assert re.fullmatch(r'make [a-z-]+(?: [A-Z_0-9]+="[^"]*")*', run), run


def test_no_expression_is_expanded_inside_a_shell_script() -> None:
    # Values reach the shell through env, so a tag or a file name is never
    # read as code.
    for name in JOBS[:1] + JOBS[2:]:
        for run in runs(job(name)):
            assert "${{" not in run, run


def test_every_action_of_every_workflow_is_pinned_by_commit() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        uses = re.findall(r"uses: (\S+)(.*)$", path.read_text(), re.MULTILINE)
        for use, comment in uses:
            if use.startswith("./"):
                continue
            assert re.search(r"@[0-9a-f]{40}$", use), (path.name, use)
            assert re.fullmatch(r"\s+# v\d+\.\d+\.\d+", comment), (path.name, use)


def test_the_release_script_uses_the_locked_packaging() -> None:
    lock = (ROOT / "dev" / "uv.lock").read_text(encoding="utf-8")
    locked = re.search(r'^name = "packaging"\nversion = "([^"]+)"$', lock, re.MULTILINE)
    pinned = re.search(r"^PACKAGING_VERSION := (\S+)$", MAKEFILE, re.MULTILINE)
    assert locked and pinned
    assert pinned.group(1) == locked.group(1)


@pytest.mark.parametrize(
    "target", ["release-guard", "release-notes", "release-record", "release-verify"]
)
def test_the_make_targets_exist(target: str) -> None:
    assert re.search(rf"^{target}:", MAKEFILE, re.MULTILINE)


# --- the check in the jobs without a checkout ---------------------------------

SDIST = "collective_lancedb-1.0.0b4.tar.gz"
WHEEL = "collective_lancedb-1.0.0b4-py3-none-any.whl"


def check_script(name: str) -> str:
    [script] = [
        run
        for step in steps(job(name))
        if step.startswith("name: Check the files against the build")
        for run in runs(f"    steps:\n      - {step}")
    ]
    return script


def run_check(tmp_path: Path, files: dict[str, bytes], script: str) -> int:
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, data in files.items():
        (dist / name).write_bytes(data)
    env = {
        "PATH": "/usr/bin:/bin",
        "SDIST": SDIST,
        "SDIST_SHA256": hashlib.sha256(b"s").hexdigest(),
        "WHEEL": WHEEL,
        "WHEEL_SHA256": hashlib.sha256(b"w").hexdigest(),
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        check=False,
    )
    return done.returncode


@pytest.mark.parametrize("name", ["publish", "github-release"])
def test_the_check_passes_the_built_files(tmp_path: Path, name: str) -> None:
    assert run_check(tmp_path, {SDIST: b"s", WHEEL: b"w"}, check_script(name)) == 0


@pytest.mark.parametrize("name", ["publish", "github-release"])
@pytest.mark.parametrize(
    "files",
    [
        {SDIST: b"s", WHEEL: b"w", "notes.md": b"n"},
        {SDIST: b"s"},
        {SDIST: b"s", WHEEL: b"other"},
    ],
    ids=["extra", "missing", "other-bytes"],
)
def test_the_check_stops_other_files(
    tmp_path: Path, name: str, files: dict[str, bytes]
) -> None:
    assert run_check(tmp_path, files, check_script(name)) != 0


# --- ci.yml as the release's test job ----------------------------------------


def ci_jobs() -> dict[str, str]:
    body = CI.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):\n", body, flags=re.MULTILINE)[1:]
    return dict(zip(parts[::2], parts[1::2], strict=True))


def test_ci_runs_every_series_on_every_event() -> None:
    """Pushes, pull requests, a run started by hand and the release's call
    all run the four combinations: no job is limited to some events."""
    jobs = ci_jobs()
    assert set(jobs) == {"ci", "older-series"}
    for name, block in jobs.items():
        assert not re.search(r"^    if:", block, re.MULTILINE), name
    assert "inputs." not in CI
    events = CI.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    assert re.search(r"^  workflow_call:$", events, re.MULTILINE)
    assert not re.search(r"^    inputs:", events, re.MULTILINE)


def test_ci_called_from_a_tag_has_its_own_concurrency_group() -> None:
    # A tag on the commit that main's CI is running would otherwise share its
    # group, and one of the two runs would be cancelled.
    group = re.search(r"^  group: (.+)$", CI, re.MULTILINE)
    assert group
    assert "github.ref_type == 'tag'" in group.group(1)


def test_the_notes_written_by_release_notes_are_ignored_and_cleaned() -> None:
    # Otherwise a local run of make release-notes would stop the next
    # make dist ("the tree has changes").
    ignored = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", "notes/notes.md"],
        cwd=ROOT,
        check=False,
    )
    assert ignored.returncode == 0
    clean = re.search(r"^clean:.*\n\t@rm -rf (.*)$", MAKEFILE, re.MULTILINE)
    assert clean
    assert "notes" in clean.group(1).split()


def test_the_smoke_job_names_have_no_trailing_space() -> None:
    name = re.search(r"^    name: (Smoke .*)$", job("smoke"), re.MULTILINE)
    assert name
    # extras is empty for most combinations: no space may come before it.
    assert " ${{ matrix.extras }}" not in name.group(1)


# --- 22-I1: the tag and the file names reach make as environment values ----

RELEASE_TARGETS = ["release-guard", "release-notes", "release-verify"]
VALUES = ("TAG", "SDIST", "SDIST_SHA256", "WHEEL", "WHEEL_SHA256")


def recipe(target: str) -> str:
    match = re.search(rf"^{target}:.*\n((?:\t.*\n)+)", MAKEFILE, re.MULTILINE)
    assert match, target
    return match.group(1)


@pytest.mark.parametrize("target", RELEASE_TARGETS)
def test_release_targets_read_values_from_the_environment(target: str) -> None:
    # $(TAG) would put the value into the shell text of the recipe, and a
    # value given on the make command line is expanded by make itself.
    body = recipe(target)
    for name in VALUES:
        assert f"$({name})" not in body, (target, name)
    assert "$$" in body


@pytest.mark.parametrize("target", RELEASE_TARGETS)
def test_the_workflow_calls_release_targets_without_values(target: str) -> None:
    calls = re.findall(rf"run: (make {target}.*)$", RELEASE, re.MULTILINE)
    assert calls
    for call in calls:
        assert call == f"make {target}", call


def test_a_tag_with_shell_and_make_syntax_stays_a_value(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    tag = f'1`touch {marker}`$(shell touch {marker})$$(touch {marker})"x'
    shown = tmp_path / "argv"
    show = f'python3 -c \'import sys; open("{shown}", "w").write(sys.argv[-1])\''
    done = subprocess.run(
        ["make", "--no-print-directory", "release-guard", f"RELEASE_RUN={show}"],
        cwd=ROOT,
        env={**os.environ, "TAG": tag},
        check=False,
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    assert shown.read_text() == tag


# --- 22-I3: the signatures are kept for a manual recovery ------------------


def test_the_signatures_are_kept_as_their_own_artifact() -> None:
    [sign] = [s for s in steps(job("github-release")) if "sigstore/gh-action" in s]
    assert re.search(r"^ {10}upload-signing-artifacts: true$", sign, re.MULTILINE)
    checklist = (ROOT / ".github" / "release-checklist.md").read_text(encoding="utf-8")
    assert "signing-artifacts-github-release" in checklist


# --- set-version: one step sets the version and the docs that name it ------


def test_set_version_reads_the_version_from_the_environment() -> None:
    body = recipe("set-version")
    assert "$(VERSION)" not in body
    assert "$$" in body


def test_the_checklist_sets_the_version_with_make() -> None:
    checklist = (ROOT / ".github" / "release-checklist.md").read_text(encoding="utf-8")
    assert "VERSION=<version> make set-version" in checklist
