"""Build the .mo file of each .po file of the package, next to it.

    python scripts/compile_mo.py

Run by ``make dist`` with the python-gettext of dev/uv.lock (the compiler
zope.i18n uses), so that a released wheel carries its translations and
needs no environment variable to have them compiled at start-up. The .mo
files are not tracked: the .po files are the source.
"""

from __future__ import annotations

import sys
from pathlib import Path

from pythongettext.msgfmt import Msgfmt

ROOT = Path(__file__).resolve().parents[1]


def compile_all(src: Path = ROOT / "src") -> list[Path]:
    built = []
    for po in sorted(src.glob("**/locales/*/LC_MESSAGES/*.po")):
        mo = po.with_suffix(".mo")
        mo.write_bytes(Msgfmt(str(po), name=po.stem).get())
        built.append(mo)
    return built


def main() -> int:
    for mo in compile_all():
        print(f"built {mo.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
