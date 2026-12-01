"""The steps of the release workflow (.github/workflows/release.yml) that
need code.

    release.py guard TAG
        Stop unless TAG may be published: it is the version in
        pyproject.toml and a version for PyPI (no development release, no
        local part), its commit is on origin/main, CHANGES.md has its
        section and news/ has no fragments left, and PyPI answers 404 for
        it (any other answer stops it).
    release.py notes TAG --out DIR
        Write the section of TAG in CHANGES.md to DIR/notes.md and
        prerelease=true|false to $GITHUB_OUTPUT.
    release.py record DIST
        Write the names and sha256 of the sdist and the wheel in DIST to
        $GITHUB_OUTPUT and a table of them to $GITHUB_STEP_SUMMARY.
    release.py verify DIST SDIST SDIST_SHA256 WHEEL WHEEL_SHA256
        Stop unless DIST holds exactly these two files with these hashes.
    release.py pypi-state TAG SDIST SDIST_SHA256 WHEEL WHEEL_SHA256
        After a failed publish: print none, partial, all or mismatch for
        what PyPI already has of the two files (see the release checklist).
    release.py set-version VERSION
        Set VERSION in pyproject.toml, and the release it names (VERSION
        without a .devN suffix) in the pins of collective.lancedb in the
        README and the docs read by a site's people (not the measurement
        records in docs/compat/, not CHANGES.md).

Run through make (release-guard, release-notes, release-record,
release-verify, set-version), with the packaging of dev/uv.lock. The functions take the
text, git and HTTP as arguments, so that the tests can call them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion
from packaging.version import Version

PROJECT = "collective.lancedb"
PYPI_JSON = "https://pypi.org/pypi/" + PROJECT + "/{version}/json"
TIMEOUT = 30.0

Opener = Callable[..., Any]
Git = Callable[[list[str]], int]


# --- G1 ------------------------------------------------------------------------


def version_problems(tag: str, project_version: str) -> list[str]:
    """G1: the tag is the version in pyproject.toml, and one for PyPI."""
    problems = []
    if tag != project_version:
        problems.append(
            f"the tag {tag!r} is not the version {project_version!r} in pyproject.toml"
        )
    try:
        parsed = Version(tag)
    except InvalidVersion:
        return [*problems, f"{tag!r} is not a version"]
    if str(parsed) != tag:
        problems.append(f"{tag!r} is not in the normalized form {str(parsed)!r}")
    if parsed.is_devrelease:
        problems.append(f"{tag} is a development release")
    if parsed.local is not None:
        problems.append(f"{tag} has a local part")
    return problems


# --- G2 ------------------------------------------------------------------------


def main_problems(commit: str, git: Git) -> list[str]:
    """G2: the tagged commit is on origin/main (not only on another branch)."""
    if git(["merge-base", "--is-ancestor", commit, "origin/main"]) == 0:
        return []
    return [f"the commit {commit} is not on origin/main"]


def run_git(args: list[str]) -> int:
    return subprocess.run(["git", *args], check=False).returncode


# --- G3 and the notes -------------------------------------------------------


def section(version: str, changes: str) -> str | None:
    """The text of the section of version in CHANGES.md, or None."""
    heading = re.compile(rf"^## {re.escape(version)} \(.*$", re.MULTILINE)
    match = heading.search(changes)
    if match is None:
        return None
    rest = changes[match.end() :]
    following = re.search(r"^## ", rest, re.MULTILINE)
    return rest[: following.start() if following else None].strip("\n") + "\n"


def changes_problems(version: str, changes: str, news: list[str]) -> list[str]:
    """G3: CHANGES.md has a non-empty section and news/ has no fragments."""
    problems = []
    text = section(version, changes)
    if text is None:
        problems.append(f"CHANGES.md has no section '## {version} (...)'")
    elif not text.strip():
        problems.append(f"the section of {version} in CHANGES.md is empty")
    fragments = sorted(name for name in news if not name.startswith("."))
    if fragments:
        problems.append("news/ still has fragments: " + ", ".join(fragments))
    return problems


def is_prerelease(version: str) -> bool:
    return Version(version).is_prerelease


# --- G4 and what PyPI has -----------------------------------------------------


def pypi_files(
    version: str, opener: Opener = urllib.request.urlopen
) -> dict[str, Any] | None:
    """PyPI's JSON of version, or None when PyPI answers 404.

    Any other answer or failure stops: the version is taken as missing only
    when PyPI says so.
    """
    url = PYPI_JSON.format(version=version)
    try:
        with opener(url, timeout=TIMEOUT) as response:
            found = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise SystemExit(f"PyPI answered {error.code} for {version}") from None
    except (OSError, ValueError) as error:
        # URLError and timeouts are OSErrors.
        raise SystemExit(f"PyPI could not be asked about {version}: {error}") from None
    if not isinstance(found, dict):
        # A 200 that is not an object (null, a list) is not "missing".
        raise SystemExit(f"PyPI gave an answer of an unknown shape for {version}")
    return found


def pypi_problems(version: str, opener: Opener = urllib.request.urlopen) -> list[str]:
    """G4: PyPI answers 404 for the version."""
    try:
        found = pypi_files(version, opener)
    except SystemExit as stop:
        return [str(stop)]
    if found is not None:
        return [f"{version} is on PyPI already"]
    return []


def uploaded_files(found: dict[str, Any]) -> dict[str, str]:
    """The names and sha256 of the files in PyPI's JSON of a version.

    An answer without its list of files, or with an entry that lacks a name
    or a sha256, stops: it is not read as "no files".
    """
    urls = found.get("urls")
    if not isinstance(urls, list):
        raise SystemExit("PyPI's answer has no list of files")
    have = {}
    for entry in urls:
        name = entry.get("filename") if isinstance(entry, dict) else None
        digests = entry.get("digests") if isinstance(entry, dict) else None
        digest = digests.get("sha256") if isinstance(digests, dict) else None
        if not isinstance(name, str) or not isinstance(digest, str):
            raise SystemExit("PyPI's answer has a file without a name or a sha256")
        have[name] = digest
    return have


def upload_state(expected: dict[str, str], found: dict[str, Any] | None) -> str:
    """What PyPI has of the expected files: none, partial, all or mismatch.

    mismatch: a file on PyPI is not one of the expected files with its hash.
    It is never read as success.
    """
    if found is None:
        return "none"
    have = uploaded_files(found)
    if any(expected.get(name) != digest for name, digest in have.items()):
        return "mismatch"
    if not have:
        return "none"
    return "all" if set(have) == set(expected) else "partial"


# --- the built files ----------------------------------------------------------


def dist_names(dist: Path) -> list[str]:
    """The files of dist, without hidden ones: uv build writes a .gitignore
    there, which upload-artifact and ls leave out too."""
    return sorted(p.name for p in dist.iterdir() if not p.name.startswith("."))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def record(dist: Path) -> dict[str, str]:
    """The names and hashes of the sdist and the wheel, the only files."""
    names = dist_names(dist)
    sdists = [n for n in names if n.endswith(".tar.gz")]
    wheels = [n for n in names if n.endswith(".whl")]
    if len(sdists) != 1 or len(wheels) != 1 or len(names) != 2:
        raise SystemExit(f"{dist} must hold one sdist and one wheel, not {names}")
    # The names go into outputs, make and the shell of later jobs.
    plain = [n for n in names if re.fullmatch(r"[A-Za-z0-9._+-]+", n)]
    if plain != names:
        raise SystemExit(f"{dist} has a file name that is not plain: {names}")
    return {
        "sdist": sdists[0],
        "sdist_sha256": sha256(dist / sdists[0]),
        "wheel": wheels[0],
        "wheel_sha256": sha256(dist / wheels[0]),
    }


def verify_problems(dist: Path, expected: dict[str, str]) -> list[str]:
    """Problems unless dist holds exactly the expected files and hashes."""
    names = dist_names(dist)
    if names != sorted(expected):
        return [f"{dist} holds {names}, not {sorted(expected)}"]
    return [
        f"{name} has sha256 {sha256(dist / name)}, not {digest}"
        for name, digest in expected.items()
        if sha256(dist / name) != digest
    ]


def append(variable: str, text: str) -> None:
    target = os.environ.get(variable)
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(text)


# --- the version --------------------------------------------------------------

_PROJECT_TABLE = re.compile(r"^\[project\][ \t]*$", re.MULTILINE)
_NEXT_TABLE = re.compile(r"^\[", re.MULTILINE)
_VERSION_LINE = re.compile(r'^(version[ \t]*=[ \t]*)"[^"\n]*"', re.MULTILINE)


def set_project_version(text: str, version: str) -> str:
    """pyproject.toml with version in [project]; nothing else changes."""
    table = _PROJECT_TABLE.search(text)
    if table is None:
        raise SystemExit("pyproject.toml has no [project] table")
    end = _NEXT_TABLE.search(text, table.end())
    line = _VERSION_LINE.search(
        text, table.end(), len(text) if end is None else end.start()
    )
    if line is None:
        raise SystemExit("pyproject.toml has no version in [project]")
    return f'{text[: line.start()]}{line.group(1)}"{version}"{text[line.end() :]}'


def repin(text: str, old: str, new: str) -> str:
    """The pins collective.lancedb==old (with or without an extra) as new."""
    pin = re.compile(rf"(collective\.lancedb(?:\[\w+\])?==){re.escape(old)}(?![\w.])")
    return pin.sub(rf"\g<1>{new}", text)


def release_of(version: str) -> str:
    """The release a version names: a development version the one it
    comes before."""
    return re.sub(r"\.dev\d+$", "", version)


def pinned_pages(root: Path) -> list[Path]:
    """The README and the docs a site's people read."""
    docs = sorted(p for p in (root / "docs").rglob("*.md") if "compat" not in p.parts)
    return [root / "README.md", *docs]


def set_version(version: str, root: Path = Path(".")) -> int:
    try:
        parsed = Version(version)
    except InvalidVersion:
        raise SystemExit(f"{version!r} is not a version") from None
    if str(parsed) != version or parsed.local is not None:
        raise SystemExit(
            f"{version!r} is not a normalized version without a local part"
        )
    pyproject = root / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    old = release_of(str(tomllib.loads(text)["project"]["version"]))
    new = release_of(version)
    pyproject.write_text(set_project_version(text, version), encoding="utf-8")
    for page in pinned_pages(root):
        page.write_text(
            repin(page.read_text(encoding="utf-8"), old, new), encoding="utf-8"
        )
    print(f"version {version}; the README and the docs install {new}")
    return 0


# --- commands -----------------------------------------------------------------


def guard(tag: str) -> int:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    found = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if found.returncode != 0:
        print(f"::error::there is no tag {tag}")
        return 1
    commit = found.stdout.strip()
    problems = version_problems(tag, str(pyproject["project"]["version"]))
    problems += main_problems(commit, run_git)
    problems += changes_problems(
        tag,
        Path("CHANGES.md").read_text(encoding="utf-8"),
        [p.name for p in Path("news").iterdir()],
    )
    problems += pypi_problems(tag)
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print(f"{tag} may be published")
    return 1 if problems else 0


def notes(tag: str, out: Path) -> int:
    text = section(tag, Path("CHANGES.md").read_text(encoding="utf-8"))
    if text is None or not text.strip():
        print(f"::error::CHANGES.md has no section for {tag}")
        return 1
    out.mkdir(parents=True, exist_ok=True)
    (out / "notes.md").write_text(text, encoding="utf-8")
    prerelease = "true" if is_prerelease(tag) else "false"
    append("GITHUB_OUTPUT", f"prerelease={prerelease}\n")
    print(f"prerelease={prerelease}")
    return 0


def record_command(dist: Path) -> int:
    found = record(dist)
    append("GITHUB_OUTPUT", "".join(f"{k}={v}\n" for k, v in found.items()))
    append(
        "GITHUB_STEP_SUMMARY",
        "| File | sha256 |\n|---|---|\n"
        f"| {found['sdist']} | {found['sdist_sha256']} |\n"
        f"| {found['wheel']} | {found['wheel_sha256']} |\n",
    )
    for key, value in found.items():
        print(f"{key}={value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("guard").add_argument("tag")
    notes_parser = commands.add_parser("notes")
    notes_parser.add_argument("tag")
    notes_parser.add_argument("--out", type=Path, required=True)
    commands.add_parser("record").add_argument("dist", type=Path)
    commands.add_parser("set-version").add_argument("version")
    for name, first in (("verify", "dist"), ("pypi-state", "tag")):
        command = commands.add_parser(name)
        command.add_argument(first)
        for argument in ("sdist", "sdist_sha256", "wheel", "wheel_sha256"):
            command.add_argument(argument)
    args = parser.parse_args(argv)
    if args.command == "guard":
        return guard(args.tag)
    if args.command == "notes":
        return notes(args.tag, args.out)
    if args.command == "record":
        return record_command(args.dist)
    if args.command == "set-version":
        return set_version(args.version)
    expected = {args.sdist: args.sdist_sha256, args.wheel: args.wheel_sha256}
    if args.command == "verify":
        problems = verify_problems(Path(args.dist), expected)
        for problem in problems:
            print(f"::error::{problem}")
        return 1 if problems else 0
    print(upload_state(expected, pypi_files(args.tag)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
