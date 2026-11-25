"""scripts/compile_mo.py: the translations are built from the .po files."""

from __future__ import annotations

import gettext
import importlib.util
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "compile_mo", ROOT / "scripts" / "compile_mo.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["compile_mo"] = module
    spec.loader.exec_module(module)
    return module


def test_each_po_gets_a_mo_next_to_it(tmp_path: Path) -> None:
    folder = tmp_path / "src" / "pkg" / "locales" / "ja" / "LC_MESSAGES"
    folder.mkdir(parents=True)
    (folder / "pkg.po").write_text(
        'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        'msgid "hello"\nmsgstr "\u3053\u3093\u306b\u3061\u306f"\n',
        encoding="utf-8",
    )
    built = load().compile_all(tmp_path / "src")
    mo = folder / "pkg.mo"
    assert built == [mo]
    with mo.open("rb") as stream:
        assert (
            gettext.GNUTranslations(stream).gettext("hello")
            == "\u3053\u3093\u306b\u3061\u306f"
        )
