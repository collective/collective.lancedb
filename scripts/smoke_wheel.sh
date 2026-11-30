#!/usr/bin/env bash
# Install a wheel into an empty virtual environment and run a Plone site on
# it: profile install, first build, one search, the status page, uninstall.
#
#   scripts/smoke_wheel.sh <wheel> <plone version> <python version> [extras]
#
# UV names the uv binary (the Makefile passes the pinned one). Versions are
# constrained by Plone's constraints for that version, the lancedb and
# pylance pair of dev/uv.lock, and series/pins-<series>.txt when there is one.
# Nothing of the source tree is importable: the test runs from a copy of
# scripts/smoke in a temporary directory, with python -I.
set -euo pipefail

wheel="$(realpath "$1")"
plone_version="$2"
python_version="$3"
extras="${4:-}"
uv="${UV:-uv}"
root="$(cd "$(dirname "$0")/.." && pwd)"
series="${plone_version%.*}"

# Kept after the run (make clean removes .smoke); never reused.
work="$root/.smoke/${plone_version}-${python_version}${extras:+-$extras}"
if [ -e "$work" ]; then
    echo "$work exists: run make clean first" >&2
    exit 2
fi
mkdir -p "$work"

# --project: the seed (pip; setuptools and wheel on Python 3.11) is
# resolved with the settings of dev/pyproject.toml, the 10-day rule among
# them.
"$uv" venv --project "$root/dev" --quiet --seed --python "$python_version" "$work/venv"
python="$work/venv/bin/python"

constraints="$work/constraints.txt"
{
    echo "-c https://dist.plone.org/release/${plone_version}/constraints.txt"
    python3 - "$root/dev/uv.lock" <<'EOF'
import sys
import tomllib

with open(sys.argv[1], "rb") as lock:
    packages = tomllib.load(lock)["package"]
for package in packages:
    if package["name"] in ("lancedb", "pylance"):
        print(f'{package["name"]}=={package["version"]}')
EOF
    if [ -f "$root/series/pins-${series}.txt" ]; then
        grep -v '^#' "$root/series/pins-${series}.txt"
    fi
} > "$constraints"

target="$wheel"
if [ -n "$extras" ]; then
    target="collective.lancedb[${extras}] @ file://${wheel}"
fi
"$python" -m pip install --quiet --disable-pip-version-check \
    -c "$constraints" "$target" plone.app.testing pytest pytest-plone

cp -r "$root/scripts/smoke" "$work/smoke"
printf '[pytest]\naddopts = -p no:cacheprovider\n' > "$work/smoke/pytest.ini"
# Every installed version, for the checklist.
"$python" -m pip freeze --disable-pip-version-check --all
cd "$work/smoke"
"$python" -I -m pytest -q -c "$work/smoke/pytest.ini" "$work/smoke"
