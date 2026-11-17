from __future__ import annotations

import importlib.metadata
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_env.py"
PLONE = importlib.metadata.version("Products.CMFPlone")


def run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_right_environment_passes() -> None:
    assert run(PLONE).returncode == 0
    assert run(PLONE, "--require", "json", "--require", "pyarrow").returncode == 0


def test_wrong_plone_version_fails() -> None:
    result = run("0.0")
    assert result.returncode == 1
    assert "expected 0.0" in result.stderr


def test_required_module_that_cannot_be_imported_fails() -> None:
    result = run(PLONE, "--require", "json", "--require", "no_such_module_xyz")
    assert result.returncode == 1
    assert "no_such_module_xyz" in result.stderr
    assert "json" not in result.stderr


def test_malformed_arguments_are_refused() -> None:
    for arguments in ([], ["--require", "json"], [PLONE, "json"], [PLONE, "--require"]):
        result = run(*arguments)
        assert result.returncode == 2, arguments
        assert "usage" in result.stderr
