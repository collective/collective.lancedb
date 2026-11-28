"""The translations of a release are built with the python-gettext of
dev/uv.lock (the one zope.i18n uses)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_makefile_uses_the_locked_python_gettext() -> None:
    lock = tomllib.loads((ROOT / "dev" / "uv.lock").read_text())
    [locked] = [p["version"] for p in lock["package"] if p["name"] == "python-gettext"]
    makefile = (ROOT / "Makefile").read_text()
    match = re.search(r"^PYTHON_GETTEXT_VERSION := (\S+)$", makefile, re.M)
    assert match, "PYTHON_GETTEXT_VERSION is not set in the Makefile"
    assert match.group(1) == locked


def test_built_translations_are_not_tracked() -> None:
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert "*.mo" in ignored
