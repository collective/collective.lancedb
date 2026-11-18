"""scripts/check_dist.py: what a published sdist and wheel must hold."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_dist", ROOT / "scripts" / "check_dist.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_dist"] = module
    spec.loader.exec_module(module)
    return module


check_dist = load()

DATA = ["collective/lancedb/configure.zcml", "collective/lancedb/x/view.pt"]
METADATA = """Metadata-Version: 2.4
Name: collective.lancedb
Requires-Python: >=3.11
License-Expression: GPL-2.0-only
License-File: LICENSE
Provides-Extra: vector
Provides-Extra: test

Body.
"""


def sdist(path: Path, names: list[str]) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for name in names:
            info = tarfile.TarInfo(f"collective_lancedb-1/{name}")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    return path


def wheel(path: Path, names: list[str], metadata: str = METADATA) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
        archive.writestr("collective_lancedb-1.dist-info/METADATA", metadata)
    return path


def good(tmp_path: Path) -> tuple[Path, Path]:
    return (
        sdist(tmp_path / "s.tar.gz", [f"src/{n}" for n in DATA] + ["pyproject.toml"]),
        wheel(tmp_path / "w.whl", DATA),
    )


def test_complete_archives_pass(tmp_path: Path) -> None:
    assert check_dist.check(*good(tmp_path), DATA) == []


def test_a_missing_template_is_found(tmp_path: Path) -> None:
    s = sdist(tmp_path / "s.tar.gz", ["src/collective/lancedb/configure.zcml"])
    w = wheel(tmp_path / "w.whl", ["collective/lancedb/configure.zcml"])
    assert check_dist.check(s, w, DATA) == [
        "sdist lacks src/collective/lancedb/x/view.pt",
        "wheel lacks collective/lancedb/x/view.pt",
    ]


@pytest.mark.parametrize(
    "name",
    [
        "tests/test_x.py",
        "probes/g.py",
        "docs/compat/raw/r.json",
        "bench/b.py",
        ".local/notes.md",
        ".series/6.0/x",
        ".tools/bin/uv",
        "scripts/check_forbidden.py",
    ],
)
def test_development_files_are_refused(tmp_path: Path, name: str) -> None:
    s = sdist(tmp_path / "s.tar.gz", [f"src/{n}" for n in DATA] + [name])
    w = wheel(tmp_path / "w.whl", [*DATA, name])
    assert check_dist.check(s, w, DATA) == [
        f"sdist ships {name}",
        f"wheel ships {name}",
    ]


def test_package_paths_are_not_taken_for_development_files(tmp_path: Path) -> None:
    # A module of the package may be named like a development directory.
    name = "collective/lancedb/maintenance/tests_helper.py"
    s, w = good(tmp_path)
    w = wheel(tmp_path / "w2.whl", [*DATA, name])
    assert check_dist.check(s, w, DATA) == []


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("License-Expression: GPL-2.0-only\n", "metadata: no License-Expression"),
        ("License-File: LICENSE\n", "metadata: no License-File"),
        ("Requires-Python: >=3.11\n", "metadata: no Requires-Python"),
        ("Provides-Extra: vector\n", "metadata: no extra 'vector'"),
    ],
)
def test_metadata_is_checked(tmp_path: Path, line: str, problem: str) -> None:
    s, _ = good(tmp_path)
    w = wheel(tmp_path / "w.whl", DATA, METADATA.replace(line, ""))
    assert check_dist.check(s, w, DATA) == [problem]


def test_another_license_is_refused(tmp_path: Path) -> None:
    s, _ = good(tmp_path)
    w = wheel(tmp_path / "w.whl", DATA, METADATA.replace("GPL-2.0-only", "MIT"))
    [problem] = check_dist.check(s, w, DATA)
    assert problem.startswith("metadata: License-Expression is ['MIT']")


def test_package_data_lists_the_templates() -> None:
    found = check_dist.package_data_files()
    assert "collective/lancedb/browser/templates/status.pt" in found
    assert not any(name.endswith(".py") for name in found)


def test_main_prints_sha256_and_fails_on_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s = sdist(tmp_path / "s.tar.gz", [])
    w = wheel(tmp_path / "w.whl", [])
    assert check_dist.main([str(s), str(w)]) == 1
    out = capsys.readouterr().out
    assert f"sha256 {check_dist.sha256(s)}  s.tar.gz" in out
    assert "problem(s)" in out


def test_package_data_patterns_cover_every_data_file() -> None:
    # Checked without building: a new kind of file under src/ must be added
    # to the package data, or the wheel ships without it.
    import fnmatch
    import tomllib

    with open(ROOT / "pyproject.toml", "rb") as file:
        patterns = tomllib.load(file)["tool"]["setuptools"]["package-data"]["*"]
    uncovered = [
        name
        for name in check_dist.package_data_files()
        if not any(fnmatch.fnmatch(Path(name).name, p) for p in patterns)
    ]
    assert uncovered == []
