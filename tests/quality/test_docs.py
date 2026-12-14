"""The documentation matches the code: pages, links, names and versions."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from collective.lancedb import config
from collective.lancedb import reasons
from collective.lancedb.interfaces import ILanceDBSettings
from collective.lancedb.maintenance.status import WARNINGS

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def table_names(path: Path) -> set[str]:
    """The names in the first column of the page's tables."""
    text = path.read_text(encoding="utf-8")
    return set(re.findall(r"^\| `([^`]+)` \|", text, flags=re.MULTILINE))


def pages() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def test_docs_index_lists_every_page() -> None:
    listed = {
        (DOCS / target).resolve()
        for target in LINK.findall((DOCS / "index.md").read_text(encoding="utf-8"))
    }
    for page in pages():
        if page.name == "index.md" or "raw" in page.parts:
            continue
        assert page.resolve() in listed, page.relative_to(ROOT)


@pytest.mark.parametrize(
    "page",
    [ROOT / "README.md", *pages()],
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_local_links_resolve(page: Path) -> None:
    for target in LINK.findall(page.read_text(encoding="utf-8")):
        if "://" in target or target.startswith("#"):
            continue
        assert (page.parent / target.split("#")[0]).exists(), target


def test_readme_links_work_on_pypi() -> None:
    """PyPI shows the README without the repository: its links are
    absolute, and those into the repository name files that exist."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    blob = project["project"]["urls"]["Source"] + "/blob/main/"
    links = LINK.findall((ROOT / "README.md").read_text(encoding="utf-8"))
    assert links
    for target in links:
        assert "://" in target, target
        if target.startswith(blob):
            assert (ROOT / target[len(blob) :].split("#")[0]).exists(), target


#: Where the project lives.
REPOSITORY = "https://github.com/collective/collective.lancedb"


def test_project_urls_point_to_the_repository() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    urls = project["project"]["urls"]
    assert urls["Source"] == REPOSITORY
    for name, url in urls.items():
        assert url == REPOSITORY or url.startswith(REPOSITORY + "/"), name
    issues = project["tool"]["towncrier"]["issue_format"]
    assert REPOSITORY + "/issues/" in issues
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for target in LINK.findall(readme):
        if "github.com" in target:
            assert target.startswith(REPOSITORY + "/"), target


def test_readme_installs_the_release_of_this_version() -> None:
    """The version the README installs is the one being released: the
    project's version without a development suffix."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    release = re.sub(r"\.dev\d+$", "", project["project"]["version"])
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pinned = re.findall(r"collective\.lancedb(?:\[\w+\])?==([\w.]+)", readme)
    assert pinned
    assert set(pinned) == {release}


def documented_reasons() -> set[str]:
    return table_names(DOCS / "reasons.md")


def test_every_reason_is_documented() -> None:
    code = (
        reasons.AVAILABILITY
        | reasons.CALLER
        | reasons.SYNTAX
        | reasons.NOTICE
        | reasons.NOT_OFFERED
    )
    assert documented_reasons() == code


def test_every_setting_is_documented() -> None:
    names = table_names(DOCS / "configuration.md")
    for field in ILanceDBSettings.names():
        assert f"collective.lancedb.{field}" in names
    variables = {
        value
        for name, value in vars(config).items()
        if name.endswith("_ENV") and isinstance(value, str)
    }
    assert variables
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in (ROOT / "src").rglob("*.py")
    )
    variables |= set(re.findall(r"COLLECTIVE_LANCEDB_[A-Z_]+", source))
    for variable in variables:
        assert variable in names, variable
    documented = {name for name in names if name.startswith("COLLECTIVE_LANCEDB_")}
    assert documented <= variables


def test_every_status_warning_is_documented() -> None:
    assert table_names(DOCS / "operations.md") >= WARNINGS


def test_every_store_reason_is_documented() -> None:
    """Each reason that only binding the store again mends is named where
    the two actions that bind it are described."""
    from collective.lancedb.indexing.plone import STORE_REASONS

    text = (DOCS / "zeo.md").read_text(encoding="utf-8")
    assert {reason for reason in STORE_REASONS if f"`{reason}`" not in text} == set()


def makefile_combinations() -> set[tuple[str, str]]:
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    found = re.search(r"^SUPPORTED_COMBINATIONS := (.+)$", text, flags=re.MULTILINE)
    assert found is not None
    return {tuple(item.split("/")) for item in found.group(1).split()}  # type: ignore[misc]


def test_readme_combinations_match_makefile() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    table = text.split("## Supported versions", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| (6\.\d) \| ([0-9., ]+) \|$", table, flags=re.MULTILINE)
    readme = {
        (plone, python.strip())
        for plone, pythons in rows
        for python in pythons.split(",")
    }
    assert readme == makefile_combinations()


def test_classifiers_match_combinations() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    classifiers = set(project["project"]["classifiers"])
    combinations = makefile_combinations()
    plone = {
        c.rsplit(" :: ", 1)[1]
        for c in classifiers
        if c.startswith("Framework :: Plone :: 6")
    }
    python = {
        c.rsplit(" :: ", 1)[1]
        for c in classifiers
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    }
    assert plone == {series for series, _ in combinations}
    assert python == {version for _, version in combinations}


def test_actions_table_matches_the_offered_actions() -> None:
    from collective.lancedb.maintenance.actions import ACTIONS

    text = (DOCS / "operations.md").read_text(encoding="utf-8")
    table = text.split("## Maintenance actions", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| \*\*(.+?)\*\* \| .+ \| (yes|no) \|$", table, flags=re.M)
    assert rows
    documented = {title: confirm == "yes" for title, confirm in rows}
    assert documented == {a.title: a.confirm for a in ACTIONS.values()}


def release_version() -> str:
    """The version being released: a development version names the
    release it comes before."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return re.sub(r"\.dev\d+$", "", project["project"]["version"])


def user_pages() -> list[Path]:
    """The pages a site's people read; the measurements are records."""
    return [page for page in pages() if "compat" not in page.parts]


@pytest.mark.parametrize("page", user_pages(), ids=lambda p: p.name)
def test_pages_name_only_the_release_version(page: Path) -> None:
    """A version of the package that was never published must not be
    named, and the install commands name the version being released."""
    text = page.read_text(encoding="utf-8")
    named = re.findall(r"\b\d+\.\d+\.\d+(?:a|b|rc)\d+(?:\.dev\d+)?\b", text)
    assert set(named) <= {release_version()}, named
    for line in re.findall(r"^pip install .*collective\.lancedb.*$", text, re.M):
        assert re.search(
            rf"collective\.lancedb(\[\w+\])?\"?=={release_version()}\b", line
        ), line


@pytest.mark.parametrize("page", user_pages(), ids=lambda p: p.name)
def test_pages_speak_of_beta_releases(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    assert not re.search(r"\balpha (release|version)", text, re.I)


INDEX_SECTIONS = [
    "Getting started",
    "Configuration and use",
    "Maintenance",
    "Measurements",
]


def test_docs_index_puts_measurements_apart() -> None:
    text = (DOCS / "index.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+)$", text, flags=re.MULTILINE)
    assert headings == INDEX_SECTIONS
    for section in re.split(r"^## ", text, flags=re.MULTILINE)[1:]:
        title = section.splitlines()[0]
        for target in LINK.findall(section):
            if "://" in target or target.startswith("#"):
                continue
            assert (target.startswith("compat/")) == (title == "Measurements"), target


def measurement_pages() -> list[Path]:
    return sorted((DOCS / "compat").glob("*.md"))


@pytest.mark.parametrize("page", measurement_pages(), ids=lambda p: p.name)
def test_raw_results_named_by_a_page_exist(page: Path) -> None:
    """A raw result a measurement page names (`raw/<file>`, a glob allowed)
    is in docs/compat/raw: the numbers of the page can be traced to it."""
    named = re.findall(r"`(raw/[^`]*)`", page.read_text(encoding="utf-8"))
    for pattern in named:
        if pattern == "raw/":
            continue
        assert list((DOCS / "compat").glob(pattern)), pattern
