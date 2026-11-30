"""Check a built sdist and wheel before they are published.

    python scripts/check_dist.py dist/<name>.tar.gz dist/<name>.whl

- every file of the package that is not Python (ZCML, XML, page
  templates, DTML, translations) is in both;
- each .po file has its .mo next to it in both, with the translations
  the .po gives now (built with the same compiler, python-gettext);
- nothing of the development tree is (tests, probes, benchmarks, raw
  measurements, local notes, the development project, series
  environments, pinned tools);
- the sdist's pyproject.toml has no uv settings: the Plone constraints of
  development live in dev/pyproject.toml;
- the wheel's metadata names the license, its file, the Python versions
  and the ``vector`` extra.

It prints the sha256 of both files, to compare with the files uploaded.
Exit status 1 when a check fails. It reads the archives only; nothing is
extracted. ``make dist`` runs it with the python-gettext of dev/uv.lock.
"""

from __future__ import annotations

import argparse
import gettext
import hashlib
import io
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Iterable
from email.parser import HeaderParser
from pathlib import Path
from pathlib import PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

#: Paths (relative to the project root) that must never be shipped.
EXCLUDED = (
    "tests/",
    "bench/",
    "probes/",
    "docs/",
    "scripts/",
    "news/",
    "dev/",
    ".local/",
    ".series/",
    ".tools/",
    ".github/",
    ".venv/",
)

#: Header -> expected value (None: present with any value).
METADATA: dict[str, str | None] = {
    "License-Expression": "GPL-2.0-only",
    "License-File": "LICENSE",
    "Requires-Python": None,
}
EXTRAS = ("vector",)


def package_data_files(root: Path = ROOT) -> list[str]:
    """The tracked files under src/ that are not Python, relative to src/."""
    listed = subprocess.run(
        ["git", "ls-files", "src"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return sorted(
        str(PurePosixPath(name).relative_to("src"))
        for name in listed
        if not name.endswith(".py")
    )


def compile_po(data: bytes, name: str) -> bytes:
    """The .mo the compiler zope.i18n uses makes of a .po file."""
    from pythongettext.msgfmt import Msgfmt

    return bytes(Msgfmt(io.BytesIO(data), name=name).get())


def catalog_of(mo: bytes) -> dict[str, str]:
    """The translations a .mo gives (msgid -> msgstr)."""
    return dict(gettext.GNUTranslations(io.BytesIO(mo))._catalog)  # type: ignore[attr-defined]


def expected_translations(root: Path = ROOT) -> dict[str, dict[str, str]]:
    """For each tracked .po under src/: the .mo's name relative to src/ and
    the translations built from the .po as it is now."""
    found = {}
    for name in package_data_files(root):
        if name.endswith(".po"):
            po = root / "src" / name
            mo_name = name[: -len(".po")] + ".mo"
            found[mo_name] = catalog_of(compile_po(po.read_bytes(), po.stem))
    return found


def sdist_member(path: Path, name: str) -> bytes | None:
    """A file of the sdist by its name without the top directory."""
    with tarfile.open(path) as archive:
        for member in archive.getmembers():
            if "/" in member.name and member.name.split("/", 1)[1] == name:
                stream = archive.extractfile(member)
                return stream.read() if stream is not None else None
    return None


def wheel_member(path: Path, name: str) -> bytes | None:
    with zipfile.ZipFile(path) as archive:
        return archive.read(name) if name in archive.namelist() else None


def translation_problems(
    sdist: Path, wheel: Path, translations: dict[str, dict[str, str]]
) -> list[str]:
    problems = []
    for name, wanted in translations.items():
        for label, data in (
            (f"src/{name}", sdist_member(sdist, f"src/{name}")),
            (name, wheel_member(wheel, name)),
        ):
            where = "sdist" if label.startswith("src/") else "wheel"
            if data is None:
                problems.append(f"{where} lacks {label}")
            elif catalog_of(data) != wanted:
                problems.append(f"{where} has a stale {label}")
    return sorted(problems, key=lambda p: (not p.startswith("sdist"), p))


def sdist_names(path: Path) -> list[str]:
    """Names inside the sdist, without its top directory."""
    with tarfile.open(path) as archive:
        return [
            name.split("/", 1)[1]
            for name in archive.getnames()
            if "/" in name and not name.endswith("/")
        ]


def sdist_pyproject_problems(path: Path) -> list[str]:
    """The sdist's pyproject.toml must not carry uv settings."""
    with tarfile.open(path) as archive:
        for member in archive.getmembers():
            if member.name.split("/", 1)[-1:] == ["pyproject.toml"]:
                handle = archive.extractfile(member)
                assert handle is not None
                project = tomllib.loads(handle.read().decode("utf-8"))
                if "uv" in project.get("tool", {}):
                    return ["sdist pyproject.toml has uv settings ([tool.uv])"]
                return []
    return ["sdist lacks pyproject.toml"]


def wheel_names(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


def wheel_metadata(path: Path) -> list[tuple[str, str]]:
    with zipfile.ZipFile(path) as archive:
        [name] = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        text = archive.read(name).decode("utf-8")
    return list(HeaderParser().parsestr(text).items())


def missing(expected: Iterable[str], names: Iterable[str], prefix: str) -> list[str]:
    present = set(names)
    return [name for name in expected if prefix + name not in present]


def excluded(names: Iterable[str]) -> list[str]:
    return sorted(
        name
        for name in names
        if any(name.startswith(part) or f"/{part}" in f"/{name}" for part in EXCLUDED)
    )


def metadata_problems(headers: list[tuple[str, str]]) -> list[str]:
    problems = []
    for key, value in METADATA.items():
        found = [v for k, v in headers if k == key]
        if not found:
            problems.append(f"metadata: no {key}")
        elif value is not None and value not in found:
            problems.append(f"metadata: {key} is {found}, not {value!r}")
    extras = {v for k, v in headers if k == "Provides-Extra"}
    problems.extend(f"metadata: no extra {e!r}" for e in EXTRAS if e not in extras)
    return problems


def check(
    sdist: Path,
    wheel: Path,
    data: list[str],
    translations: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    problems: list[str] = []
    in_sdist = sdist_names(sdist)
    in_wheel = wheel_names(wheel)
    problems.extend(f"sdist lacks src/{n}" for n in missing(data, in_sdist, "src/"))
    problems.extend(f"wheel lacks {n}" for n in missing(data, in_wheel, ""))
    problems.extend(f"sdist ships {n}" for n in excluded(in_sdist))
    problems.extend(f"wheel ships {n}" for n in excluded(in_wheel))
    problems.extend(sdist_pyproject_problems(sdist))
    problems.extend(metadata_problems(wheel_metadata(wheel)))
    problems.extend(translation_problems(sdist, wheel, translations or {}))
    return problems


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("sdist", type=Path)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args(argv)
    problems = check(
        args.sdist, args.wheel, package_data_files(), expected_translations()
    )
    for path in (args.sdist, args.wheel):
        print(f"sha256 {sha256(path)}  {path.name}")
    for problem in problems:
        print(problem)
    print("ok" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
