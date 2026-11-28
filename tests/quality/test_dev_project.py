"""The Plone constraints of development and CI live in the development
project (dev/), not in the package's pyproject.toml, which goes into the
sdist."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def test_the_package_carries_no_uv_settings() -> None:
    # Neither the constraints nor any other uv setting: uv would read them
    # from here only when this file is a workspace root, which it is not.
    assert "uv" not in load(ROOT / "pyproject.toml").get("tool", {})


def test_the_development_project_is_a_workspace_of_the_package() -> None:
    project = load(ROOT / "dev" / "pyproject.toml")
    # Virtual: it is no package, it only holds the settings and the lock.
    assert "project" not in project
    assert project["tool"]["uv"]["workspace"]["members"] == [".."]


def test_the_development_project_holds_the_plone_constraints() -> None:
    uv = load(ROOT / "dev" / "pyproject.toml")["tool"]["uv"]
    pinned = {item.split("==")[0] for item in uv["constraint-dependencies"]}
    assert {"Products.CMFPlone", "Zope", "plone.api"} <= pinned
    # mxdev writes the block only into a project marked as managed by uv.
    assert uv["managed"] is True
    assert uv["exclude-newer"] == "10 days"


def test_the_lock_is_the_development_projects() -> None:
    lock = load(ROOT / "dev" / "uv.lock")
    assert lock["manifest"]["members"] == ["collective-lancedb"]
    [package] = [p for p in lock["package"] if p["name"] == "collective-lancedb"]
    assert package["source"] == {"editable": "../"}
    assert not (ROOT / "uv.lock").exists()


def test_the_distribution_is_built_with_the_development_settings() -> None:
    # Run at the root without --project dev, uv reads no uv settings (the
    # package's pyproject.toml has none): the build requirements would be
    # resolved without the 10-day rule and the required uv version.
    makefile = (ROOT / "Makefile").read_text()
    builds = [line for line in makefile.splitlines() if "$(UV) build" in line]
    assert builds
    for line in builds:
        assert "--project dev" in line, line


def test_the_smoke_environment_is_seeded_with_the_development_settings() -> None:
    # uv venv --seed resolves pip (and setuptools and wheel on Python 3.11):
    # without the development project it would do so without the 10-day
    # rule.
    script = (ROOT / "scripts" / "smoke_wheel.sh").read_text()
    calls = [line for line in script.splitlines() if line.lstrip().startswith('"$uv"')]
    assert calls
    for line in calls:
        assert '--project "$root/dev"' in line, line
