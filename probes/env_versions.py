"""S6 and S7: record the versions resolved for one supported combination.

Run with the Python of the combination's environment, after `make ci` for
that combination has passed (probes/run.sh does both). Writes
<name>-<pair>.json with the versions that matter for the spike.
"""

from __future__ import annotations

import importlib.metadata
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

PACKAGES = (
    "Products.CMFPlone",
    "Products.ZCatalog",
    "plone.restapi",
    "lancedb",
    "pylance",
    "lance-namespace",
    "pyarrow",
    "numpy",
    "pydantic",
    "setuptools",
    "pytest",
    "pytest-plone",
    "pytest-cov",
    "zope.pytestlayer",
    "plone.distribution",
    "plone.exportimport",
)


def main() -> int:
    name, make_ci_exit = sys.argv[1], int(sys.argv[2])
    versions = {}
    for package in PACKAGES:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    write_result(
        name,
        {
            "python_of_the_environment": platform.python_version(),
            "make_ci_exit": make_ci_exit,
            "pass": make_ci_exit == 0,
            "versions": versions,
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
