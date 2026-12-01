"""scripts/release.py: the steps of the release workflow that need code."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "release_script", ROOT / "scripts" / "release.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["release_script"] = module
    spec.loader.exec_module(module)
    return module


release = load()

CHANGES = """# Changelog

<!-- towncrier release notes start -->

## 1.0.0b4 (2026-12-10)

### Bug fixes:

- Fixed a thing.

## 1.0.0b3 (2026-11-27)

### New features:

- First release.
"""


# --- G1: the tag is the project version, and a version for PyPI ------------


@pytest.mark.parametrize("version", ["1.0.0", "1.0.0a1", "1.0.0b4", "1.0.0rc1", "2.1"])
def test_g1_passes_a_final_or_pre_release(version: str) -> None:
    assert release.version_problems(version, version) == []


@pytest.mark.parametrize(
    "version",
    [
        "1.0.0b4.dev0",
        "1.0.0.dev1",
        "1.0.0b4+local",
        "1.x",
        "v1.0.0b4",
        "1.0.0-b4",
        "1.0.0B4",
        "",
    ],
)
def test_g1_stops_a_version_that_is_not_for_pypi(version: str) -> None:
    # The same text in pyproject.toml: only the shape of the version stops it.
    assert release.version_problems(version, version) != []


def test_g1_stops_a_tag_that_is_not_the_project_version() -> None:
    problems = release.version_problems("1.0.0b4", "1.0.0b3")
    assert problems and "1.0.0b3" in problems[0]


def test_g1_compares_the_text_not_the_parsed_version() -> None:
    # 1.0.0b4 and 1.0.0b04 are the same version but not the same text.
    assert release.version_problems("1.0.0b4", "1.0.0b04") != []


# --- G2: the tagged commit is on main ----------------------------------------


class Git:
    """A stand-in for git: whether the commit is an ancestor of origin/main."""

    def __init__(self, on_main: bool) -> None:
        self.on_main = on_main
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> int:
        self.calls.append(args)
        return 0 if self.on_main else 1


def test_g2_passes_a_commit_on_main() -> None:
    git = Git(on_main=True)
    assert release.main_problems("abc123", git) == []
    assert git.calls == [["merge-base", "--is-ancestor", "abc123", "origin/main"]]


def test_g2_stops_a_commit_only_on_a_release_branch() -> None:
    assert release.main_problems("abc123", Git(on_main=False)) != []


# --- G3: CHANGES.md has the section and news/ has no fragments -------------


def test_g3_passes_a_section_and_no_fragments() -> None:
    names = [".changelog_template.jinja"]
    assert release.changes_problems("1.0.0b4", CHANGES, names) == []


def test_g3_stops_without_a_section() -> None:
    names = [".changelog_template.jinja"]
    assert release.changes_problems("1.0.0b5", CHANGES, names) != []


def test_g3_stops_an_empty_section() -> None:
    text = "## 1.0.0b4 (2026-12-10)\n\n\n## 1.0.0b3 (2026-11-27)\n\n- x\n"
    assert release.changes_problems("1.0.0b4", text, []) != []


def test_g3_stops_with_fragments_left() -> None:
    names = [".changelog_template.jinja", "+fix.bugfix.md"]
    problems = release.changes_problems("1.0.0b4", CHANGES, names)
    assert problems and "+fix.bugfix.md" in problems[0]


def test_g3_does_not_take_a_longer_version_for_the_section() -> None:
    # "## 1.0.0b4" must not match "## 1.0.0b40 (".
    text = "## 1.0.0b40 (2026-12-10)\n\n- x\n"
    assert release.changes_problems("1.0.0b4", text, []) != []


# --- G4: the version is not on PyPI yet --------------------------------------


class Response(io.BytesIO):
    status = 200

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://pypi.org/x", code, "x", {}, None)  # type: ignore[arg-type]


def opener(outcome: object):
    def open_(url: str, timeout: float) -> Response:
        assert url == "https://pypi.org/pypi/collective.lancedb/1.0.0b4/json"
        assert timeout > 0
        if isinstance(outcome, BaseException):
            raise outcome
        return Response(outcome)  # type: ignore[arg-type]

    return open_


def test_g4_passes_only_a_404() -> None:
    assert release.pypi_problems("1.0.0b4", opener(http_error(404))) == []


@pytest.mark.parametrize(
    "outcome",
    [
        b'{"urls": []}',
        TimeoutError("timed out"),
        http_error(401),
        http_error(403),
        http_error(429),
        http_error(500),
        http_error(503),
        urllib.error.URLError("no route"),
        OSError("unreachable"),
    ],
    ids=[
        "200",
        "timeout",
        "401",
        "403",
        "429",
        "500",
        "503",
        "url",
        "os",
    ],
)
def test_g4_stops_unless_pypi_said_404(outcome: object) -> None:
    assert release.pypi_problems("1.0.0b4", opener(outcome)) != []


# --- notes and pre-release ---------------------------------------------------


def test_notes_are_the_section_of_the_version() -> None:
    notes = release.section("1.0.0b4", CHANGES)
    assert notes is not None
    assert "Fixed a thing." in notes
    assert "First release." not in notes
    assert "## 1.0.0b4" not in notes


@pytest.mark.parametrize(
    ("version", "expected"),
    [("1.0.0b4", True), ("1.0.0a1", True), ("1.0.0rc1", True), ("1.0.0", False)],
)
def test_prerelease(version: str, expected: bool) -> None:
    assert release.is_prerelease(version) is expected


def test_notes_command_writes_notes_and_outputs(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "CHANGES.md").write_text(CHANGES)
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert release.main(["notes", "1.0.0b4", "--out", "notes"]) == 0
    assert "Fixed a thing." in (tmp_path / "notes" / "notes.md").read_text()
    assert output.read_text() == "prerelease=true\n"


# --- the record of the built files and the check before using them ---------


def make_dist(directory: Path, names: dict[str, bytes]) -> dict[str, str]:
    directory.mkdir(exist_ok=True)
    for name, data in names.items():
        (directory / name).write_bytes(data)
    return {name: hashlib.sha256(data).hexdigest() for name, data in names.items()}


SDIST = "collective_lancedb-1.0.0b4.tar.gz"
WHEEL = "collective_lancedb-1.0.0b4-py3-none-any.whl"


def test_record_names_both_files_and_their_hashes(tmp_path: Path) -> None:
    hashes = make_dist(tmp_path / "dist", {SDIST: b"s", WHEEL: b"w"})
    record = release.record(tmp_path / "dist")
    assert record == {
        "sdist": SDIST,
        "sdist_sha256": hashes[SDIST],
        "wheel": WHEEL,
        "wheel_sha256": hashes[WHEEL],
    }


def test_record_and_verify_leave_out_the_gitignore_of_uv_build(tmp_path: Path) -> None:
    # uv build writes dist/.gitignore; upload-artifact leaves hidden files
    # out, and ls (the check of the jobs without a checkout) does not show
    # them.
    hashes = make_dist(
        tmp_path / "dist", {SDIST: b"s", WHEEL: b"w", ".gitignore": b"*"}
    )
    assert release.record(tmp_path / "dist")["wheel"] == WHEEL
    assert (
        release.verify_problems(
            tmp_path / "dist", {SDIST: hashes[SDIST], WHEEL: hashes[WHEEL]}
        )
        == []
    )


def test_record_refuses_another_set_of_files(tmp_path: Path) -> None:
    make_dist(tmp_path / "dist", {SDIST: b"s", WHEEL: b"w", "notes.md": b"n"})
    with pytest.raises(SystemExit):
        release.record(tmp_path / "dist")


def test_verify_passes_the_built_files(tmp_path: Path) -> None:
    hashes = make_dist(tmp_path / "dist", {SDIST: b"s", WHEEL: b"w"})
    assert release.verify_problems(tmp_path / "dist", hashes) == []


@pytest.mark.parametrize(
    "files",
    [
        {SDIST: b"s", WHEEL: b"w", "notes.md": b"n"},
        {SDIST: b"s", WHEEL: b"w", WHEEL + ".sigstore.json": b"x"},
        {SDIST: b"s"},
        {SDIST: b"s", WHEEL: b"changed"},
    ],
    ids=["extra-notes", "extra-signature", "missing", "other-bytes"],
)
def test_verify_stops_other_files(tmp_path: Path, files: dict[str, bytes]) -> None:
    expected = {
        SDIST: hashlib.sha256(b"s").hexdigest(),
        WHEEL: hashlib.sha256(b"w").hexdigest(),
    }
    make_dist(tmp_path / "dist", files)
    assert release.verify_problems(tmp_path / "dist", expected) != []


# --- after a failed publish: what PyPI already has ---------------------------

EXPECTED = {SDIST: "a" * 64, WHEEL: "b" * 64}


def pypi_files(*files: tuple[str, str]) -> dict[str, Any]:
    return {"urls": [{"filename": n, "digests": {"sha256": h}} for n, h in files]}


def test_upload_state_none_when_the_version_is_missing() -> None:
    assert release.upload_state(EXPECTED, None) == "none"


def test_upload_state_partial() -> None:
    assert release.upload_state(EXPECTED, pypi_files((SDIST, "a" * 64))) == "partial"


def test_upload_state_all() -> None:
    files = pypi_files((SDIST, "a" * 64), (WHEEL, "b" * 64))
    assert release.upload_state(EXPECTED, files) == "all"


@pytest.mark.parametrize(
    "files",
    [
        ((SDIST, "c" * 64),),
        ((SDIST, "a" * 64), (WHEEL, "c" * 64)),
        ((SDIST, "a" * 64), ("collective_lancedb-1.0.0b4-other.whl", "d" * 64)),
    ],
    ids=["one-differs", "other-differs", "unknown-file"],
)
def test_upload_state_mismatch_is_never_success(
    files: tuple[tuple[str, str], ...],
) -> None:
    assert release.upload_state(EXPECTED, pypi_files(*files)) == "mismatch"


def test_pypi_files_reads_404_as_missing_and_stops_on_other_errors() -> None:
    assert release.pypi_files("1.0.0b4", opener(http_error(404))) is None
    with pytest.raises(SystemExit):
        release.pypi_files("1.0.0b4", opener(http_error(503)))


# --- 22-I2: a 200 is never read as "not on PyPI", an unknown shape stops ----


@pytest.mark.parametrize("body", [b"null", b"[]", b'"x"', b"3"])
def test_g4_stops_a_200_whose_body_is_not_an_object(body: bytes) -> None:
    assert release.pypi_problems("1.0.0b4", opener(body)) != []
    with pytest.raises(SystemExit):
        release.pypi_files("1.0.0b4", opener(body))


@pytest.mark.parametrize(
    "found",
    [
        {},
        {"info": {}},
        {"urls": None},
        {"urls": "x"},
        {"urls": [{"filename": SDIST}]},
        {"urls": [{"filename": SDIST, "digests": {}}]},
        {"urls": [{"digests": {"sha256": "a" * 64}}]},
        {"urls": ["x"]},
    ],
    ids=[
        "no-urls",
        "only-info",
        "urls-null",
        "urls-text",
        "no-digests",
        "no-sha256",
        "no-filename",
        "entry-text",
    ],
)
def test_upload_state_stops_on_an_unknown_answer(found: dict[str, Any]) -> None:
    # Not "none": that would let the publish job be run again.
    with pytest.raises(SystemExit):
        release.upload_state(EXPECTED, found)


def test_upload_state_none_for_a_known_empty_list() -> None:
    assert release.upload_state(EXPECTED, {"urls": []}) == "none"


# --- 22-I1: file names that reach make or a shell are plain -----------------


@pytest.mark.parametrize("name", ["a$(id).whl", "a`id`.tar.gz", 'a".whl', "a b.whl"])
def test_record_refuses_a_file_name_that_is_not_plain(
    tmp_path: Path, name: str
) -> None:
    other = WHEEL if name.endswith(".tar.gz") else SDIST
    make_dist(tmp_path / "dist", {name: b"x", other: b"y"})
    with pytest.raises(SystemExit):
        release.record(tmp_path / "dist")


# --- set-version: the version in pyproject.toml and the docs -----------------

PYPROJECT = """[build-system]
requires = ["setuptools>=77"]

[project]
name = "collective.lancedb"
version = "1.0.0b3"
description = "x"

[tool.other]
version = "9.9"
"""

README = """Install:

    pip install collective.lancedb==1.0.0b3 -c constraints.txt

The extra (`collective.lancedb[vector]==1.0.0b3`). Plone 6.2.2 and
otherpackage==1.0.0b3 stay as they are.
"""


def test_set_project_version_changes_only_that_line() -> None:
    changed = release.set_project_version(PYPROJECT, "1.0.0b4")
    assert changed == PYPROJECT.replace('version = "1.0.0b3"', 'version = "1.0.0b4"')
    assert 'version = "9.9"' in changed


def test_set_project_version_without_a_project_version() -> None:
    with pytest.raises(SystemExit):
        release.set_project_version("[project]\nname = 'x'\n", "1.0.0b4")


def test_repin_changes_the_package_pins_only() -> None:
    changed = release.repin(README, "1.0.0b3", "1.0.0b4")
    assert "collective.lancedb==1.0.0b4 -c" in changed
    assert "`collective.lancedb[vector]==1.0.0b4`" in changed
    assert "otherpackage==1.0.0b3" in changed
    assert "1.0.0b3" not in changed.replace("otherpackage==1.0.0b3", "")


def test_repin_does_not_take_a_longer_version() -> None:
    text = "collective.lancedb==1.0.0b30\n"
    assert release.repin(text, "1.0.0b3", "1.0.0b4") == text


def make_tree(root: Path) -> None:
    (root / "docs" / "compat").mkdir(parents=True)
    (root / "pyproject.toml").write_text(PYPROJECT)
    (root / "README.md").write_text(README)
    (root / "docs" / "install.md").write_text(
        "pip install collective.lancedb==1.0.0b3\n"
    )
    (root / "docs" / "compat" / "old.md").write_text("collective.lancedb==1.0.0b3\n")
    (root / "CHANGES.md").write_text("## 1.0.0b3 (2026-11-27)\n")


@pytest.mark.parametrize(
    ("version", "pinned"),
    [("1.0.0b4", "1.0.0b4"), ("1.0.0", "1.0.0"), ("1.0.0b5.dev0", "1.0.0b5")],
)
def test_set_version_command(
    tmp_path: Path, monkeypatch, version: str, pinned: str
) -> None:
    # A development version names the release it comes before, as the docs
    # tests ask.
    make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert release.main(["set-version", version]) == 0
    assert f'version = "{version}"' in (tmp_path / "pyproject.toml").read_text()
    assert f"collective.lancedb=={pinned} -c" in (tmp_path / "README.md").read_text()
    install = (tmp_path / "docs" / "install.md").read_text()
    assert install == f"pip install collective.lancedb=={pinned}\n"
    # The measurement records and the changelog keep the versions they name.
    assert (tmp_path / "docs" / "compat" / "old.md").read_text().endswith("==1.0.0b3\n")
    assert (tmp_path / "CHANGES.md").read_text() == "## 1.0.0b3 (2026-11-27)\n"


@pytest.mark.parametrize(
    "version", ["", "1.x", "v1.0.0b4", "1.0.0-b4", "1.0.0b4+local"]
)
def test_set_version_refuses_a_version_that_is_not_for_pypi(
    tmp_path: Path, monkeypatch, version: str
) -> None:
    make_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        release.main(["set-version", version])
    assert 'version = "1.0.0b3"' in (tmp_path / "pyproject.toml").read_text()
