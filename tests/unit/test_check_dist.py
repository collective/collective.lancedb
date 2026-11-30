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

#: "Enter the words to search for." in Japanese.
ENTER_JA = (
    "\u691c\u7d22\u8a9e\u3092\u5165\u529b\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
)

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


#: The pyproject.toml of a good sdist: no uv settings.
PYPROJECT = b'[project]\nname = "collective.lancedb"\n'


def sdist(path: Path, names: list[str], pyproject: bytes | None = PYPROJECT) -> Path:
    """An sdist of ``names``, with a pyproject.toml unless ``pyproject`` is
    None."""
    if pyproject is not None and "pyproject.toml" not in names:
        names = [*names, "pyproject.toml"]
    with tarfile.open(path, "w:gz") as archive:
        for name in names:
            data = pyproject if name == "pyproject.toml" else b"x"
            info = tarfile.TarInfo(f"collective_lancedb-1/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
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


@pytest.mark.parametrize(
    "settings",
    [
        b'[tool.uv]\nconstraint-dependencies = ["Zope==6.2"]\n',
        b'[tool.uv]\nexclude-newer = "10 days"\n',
    ],
)
def test_uv_settings_in_the_sdist_are_refused(tmp_path: Path, settings: bytes) -> None:
    # The Plone constraints of development belong to dev/, not to the
    # project file that installs the package.
    names = [f"src/{n}" for n in DATA] + ["pyproject.toml"]
    s = sdist(tmp_path / "s.tar.gz", names, PYPROJECT + settings)
    w = wheel(tmp_path / "w.whl", DATA)
    assert check_dist.check(s, w, DATA) == [
        "sdist pyproject.toml has uv settings ([tool.uv])"
    ]


def test_an_sdist_without_pyproject_is_refused(tmp_path: Path) -> None:
    s = sdist(tmp_path / "s.tar.gz", [f"src/{n}" for n in DATA], pyproject=None)
    w = wheel(tmp_path / "w.whl", DATA)
    assert check_dist.check(s, w, DATA) == ["sdist lacks pyproject.toml"]


def test_other_tool_settings_in_the_sdist_pass(tmp_path: Path) -> None:
    names = [f"src/{n}" for n in DATA] + ["pyproject.toml"]
    s = sdist(
        tmp_path / "s.tar.gz", names, PYPROJECT + b"[tool.ruff]\nline-length = 88\n"
    )
    assert check_dist.check(s, wheel(tmp_path / "w.whl", DATA), DATA) == []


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
        "dev/uv.lock",
        "scripts/check_forbidden.py",
        ".github/release-checklist.md",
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


# -- translations ---------------------------------------------------------------

PO = "collective/lancedb/locales/ja/LC_MESSAGES/collective.lancedb.po"
MO = PO[: -len(".po")] + ".mo"
PO_TEXT = (
    'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
    f'msgid "search_enter_words"\nmsgstr "{ENTER_JA}"\n'
)


def mo_bytes(po_text: str) -> bytes:
    return check_dist.compile_po(po_text.encode("utf-8"), "collective.lancedb")


def archives_with(tmp_path: Path, files: dict[str, bytes]) -> tuple[Path, Path]:
    s = tmp_path / "s.tar.gz"
    with tarfile.open(s, "w:gz") as archive:
        for name in [*DATA, PO]:
            data = b"x"
            info = tarfile.TarInfo(f"collective_lancedb-1/src/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name, data in files.items():
            info = tarfile.TarInfo(f"collective_lancedb-1/src/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("collective_lancedb-1/pyproject.toml")
        info.size = len(PYPROJECT)
        archive.addfile(info, io.BytesIO(PYPROJECT))
    w = tmp_path / "w.whl"
    with zipfile.ZipFile(w, "w") as archive:
        for name in [*DATA, PO]:
            archive.writestr(name, "x")
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("collective_lancedb-1.dist-info/METADATA", METADATA)
    return s, w


def expected(po_text: str = PO_TEXT) -> dict[str, dict[str, str]]:
    return {MO: check_dist.catalog_of(mo_bytes(po_text))}


def test_translations_built_from_the_po_pass(tmp_path: Path) -> None:
    s, w = archives_with(tmp_path, {MO: mo_bytes(PO_TEXT)})
    assert check_dist.check(s, w, [*DATA, PO], expected()) == []


def test_a_missing_mo_is_found(tmp_path: Path) -> None:
    s, w = archives_with(tmp_path, {})
    assert check_dist.check(s, w, [*DATA, PO], expected()) == [
        f"sdist lacks src/{MO}",
        f"wheel lacks {MO}",
    ]


def test_a_stale_translation_is_found(tmp_path: Path) -> None:
    # Only a msgstr changed in the .po; the .mo was not built again.
    old = mo_bytes(PO_TEXT.replace(ENTER_JA, "old"))
    s, w = archives_with(tmp_path, {MO: old})
    assert check_dist.check(s, w, [*DATA, PO], expected()) == [
        f"sdist has a stale src/{MO}",
        f"wheel has a stale {MO}",
    ]


def test_a_new_message_missing_from_the_mo_is_found(tmp_path: Path) -> None:
    newer = (
        PO_TEXT + '\nmsgid "search_results_count_hybrid"\nmsgstr "${number} \u4ef6"\n'
    )
    s, w = archives_with(tmp_path, {MO: mo_bytes(PO_TEXT)})
    assert check_dist.check(s, w, [*DATA, PO], expected(newer)) == [
        f"sdist has a stale src/{MO}",
        f"wheel has a stale {MO}",
    ]


def test_translations_expected_from_the_tracked_po_files() -> None:
    found = check_dist.expected_translations()
    assert MO in found
    assert found[MO]["search_enter_words"] == ENTER_JA
