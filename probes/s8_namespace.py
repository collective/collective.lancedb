"""S8: the PEP 420 `collective` namespace next to a pkg_resources-style add-on.

Plone 6.0 and 6.1 environments commonly hold `collective.*` add-ons that
declare the namespace with pkg_resources. This probe checks whether this
package (PEP 420, no `src/collective/__init__.py`) and such an add-on can
both be imported from one environment.

- `collective.nsprobe` is a throwaway add-on in the old style: setup.py with
  `namespace_packages=["collective"]` and
  `__import__("pkg_resources").declare_namespace(__name__)` in
  `collective/__init__.py`. It is built in a temporary directory and never
  published.
- Environments (the setuptools of each Plone series at its runtime):
  6.0.15 / Python 3.11 / setuptools 75.8.2, 6.1.5 / 3.12 / 81.0.0,
  6.2.2 / 3.13 / 81.0.0, and 6.2.2 / 3.13 with setuptools 84.2.1 (no
  pkg_resources; the setuptools of Plone 6.2.3).
- Install forms: each package as a wheel or editable, 4 combinations.
- collective.lancedb is built with build isolation (as users install it);
  collective.nsprobe is built with the environment's own setuptools.
- Pre-registered expectation: wheel + wheel imports both in every
  environment (a pass); combinations with an editable install are recorded
  only.

These throwaway environments are made with `uv venv` and `uv pip`, outside
the project; the project itself never uses `uv pip`.
Budget: 15 minutes per environment.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

REPO = Path(__file__).resolve().parents[1]
UV = str(REPO / ".tools" / "bin" / "uv")
BUDGET_SECONDS = 15 * 60
ENVIRONMENTS = [
    {"name": "plone-6.0.15", "python": "3.11", "setuptools": "75.8.2"},
    {"name": "plone-6.1.5", "python": "3.12", "setuptools": "81.0.0"},
    {"name": "plone-6.2.2", "python": "3.13", "setuptools": "81.0.0"},
    {"name": "plone-6.2.2+setuptools-84", "python": "3.13", "setuptools": "84.2.1"},
]
FORMS = [
    ("wheel", "wheel"),
    ("wheel", "editable"),
    ("editable", "wheel"),
    ("editable", "editable"),
]


def sh(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    # The throwaway environments must not pick up the repository's uv
    # settings (dev/pyproject.toml, whose Plone 6.2 constraints pin
    # setuptools) or any other uv configuration: no config files, a neutral
    # working directory, and the 10-day rule given explicitly.
    env = {**os.environ, "UV_EXCLUDE_NEWER": "10 days", "UV_NO_CONFIG": "1"}
    return subprocess.run(
        args, cwd=cwd or tempfile.gettempdir(), capture_output=True, text=True, env=env
    )


def make_nsprobe(root: Path) -> Path:
    pkg = root / "collective.nsprobe"
    (pkg / "collective" / "nsprobe").mkdir(parents=True)
    (pkg / "setup.py").write_text(
        textwrap.dedent(
            """\
            from setuptools import find_packages, setup

            setup(
                name="collective.nsprobe",
                version="1.0",
                packages=find_packages(),
                namespace_packages=["collective"],
            )
            """
        )
    )
    (pkg / "collective" / "__init__.py").write_text(
        '__import__("pkg_resources").declare_namespace(__name__)\n'
    )
    (pkg / "collective" / "nsprobe" / "__init__.py").write_text("")
    return pkg


def install(
    venv: Path, target: str, form: str, isolated: bool
) -> subprocess.CompletedProcess[str]:
    args = [UV, "pip", "install", "--quiet", "--python", str(venv / "bin" / "python")]
    if not isolated:
        args.append("--no-build-isolation")
    args += ["-e", target] if form == "editable" else [target]
    return sh(*args)


def run_env(
    env: dict[str, str], tmp: Path, nsprobe: Path, wheel_dir: Path
) -> dict[str, object]:
    results = []
    start = time.monotonic()
    for lancedb_form, nsprobe_form in FORMS:
        if time.monotonic() - start > BUDGET_SECONDS:
            results.append({"forms": [lancedb_form, nsprobe_form], "outcome": "budget"})
            continue
        venv = tmp / f"{env['name']}-{lancedb_form}-{nsprobe_form}"
        steps = [
            sh(UV, "venv", "--quiet", "--python", env["python"], str(venv)),
            sh(
                UV,
                "pip",
                "install",
                "--quiet",
                "--python",
                str(venv / "bin" / "python"),
                f"setuptools=={env['setuptools']}",
                "wheel",
            ),
        ]
        lancedb_target = (
            str(REPO)
            if lancedb_form == "editable"
            else str(next(wheel_dir.glob("*.whl")))
        )
        steps.append(install(venv, lancedb_target, lancedb_form, isolated=True))
        steps.append(install(venv, str(nsprobe), nsprobe_form, isolated=False))
        failed = next((s for s in steps if s.returncode != 0), None)
        if failed is not None:
            results.append(
                {
                    "forms": [lancedb_form, nsprobe_form],
                    "outcome": "install failed",
                    "error": failed.stderr.strip().splitlines()[-1:]
                    if failed.stderr
                    else [],
                }
            )
            continue
        facts = sh(
            str(venv / "bin" / "python"),
            "-c",
            "import importlib.metadata as m, importlib.util as u;"
            "print(m.version('setuptools'), u.find_spec('pkg_resources') is not None)",
        ).stdout.split()
        check = sh(
            str(venv / "bin" / "python"),
            "-c",
            "import collective.lancedb, collective.nsprobe; print('both imported')",
        )
        results.append(
            {
                "forms": [lancedb_form, nsprobe_form],
                "outcome": "imports" if check.returncode == 0 else "import failed",
                "setuptools_installed": facts[0] if facts else None,
                "pkg_resources_available": facts[1] == "True"
                if len(facts) > 1
                else None,
                "error": check.stderr.strip().splitlines()[-1:]
                if check.returncode
                else [],
            }
        )
    wheel_pair = next(r for r in results if r["forms"] == ["wheel", "wheel"])
    return {
        **env,
        "wheel_and_wheel_pass": wheel_pair["outcome"] == "imports",
        "combinations": results,
        "seconds": round(time.monotonic() - start, 1),
    }


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        nsprobe = make_nsprobe(tmp)
        wheel_dir = tmp / "wheel"
        built = sh(UV, "build", "--wheel", "--quiet", "-o", str(wheel_dir), str(REPO))
        if built.returncode != 0:
            print(built.stderr, file=sys.stderr)
            return 1
        envs = [run_env(env, tmp, nsprobe, wheel_dir) for env in ENVIRONMENTS]
    for env in envs:
        print(
            env["name"],
            [(c["forms"], c["outcome"]) for c in env["combinations"]],
            file=sys.stderr,
        )
    summary = {
        "wheel_and_wheel_pass_everywhere": all(e["wheel_and_wheel_pass"] for e in envs),
        "editable_results_recorded_only": True,
    }
    write_result("s8-1", {"summary": summary, "environments": envs})
    return 0


if __name__ == "__main__":
    sys.exit(main())
