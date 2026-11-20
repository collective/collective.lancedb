"""Every file of Plone that mentions SearchableText is a known entry point.

``KNOWN`` lists the files of Plone that pass SearchableText to the catalog,
each checked against the index. When a Plone release adds a file that
mentions it, this test fails: a new entry point could pass the text in a
way the index has not been checked against.
"""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

#: Known files, the same in every supported series.
KNOWN = {
    "Products/CMFCore/PortalContent.py",
    "Products/CMFCore/interfaces/_content.py",
    "Products/CMFPlone/browser/search.py",
    "Products/CMFPlone/browser/templates/search.pt",
    "Products/CMFPlone/profiles/default/catalog.xml",
    "Products/PluginIndexes/interfaces.py",
    "Products/ZCatalog/interfaces.py",
    "plone/app/caching/interfaces.py",
    "plone/app/caching/operations/utils.py",
    "plone/app/content/browser/contents/__init__.py",
    "plone/app/content/browser/vocabulary.py",
    "plone/app/contenttypes/indexers.py",
    "plone/app/contenttypes/indexers.zcml",
    "plone/app/dexterity/textindexer/__init__.py",
    "plone/app/dexterity/textindexer/behavior.py",
    "plone/app/dexterity/textindexer/configure.zcml",
    "plone/app/dexterity/textindexer/schemaeditor.py",
    "plone/app/discussion/configure.zcml",
    "plone/app/event/browser/event_listing.py",
    "plone/app/layout/viewlets/searchbox.pt",
    "plone/app/portlets/exportimport/portlets.py",
    "plone/app/portlets/portlets/search.pt",
    "plone/app/querystring/profiles/default/registry.xml",
    "plone/app/querystring/querybuilder.py",
    "plone/app/redirector/browser.py",
    "plone/app/redirector/interfaces.py",
    "plone/app/relationfield/source.py",
    "plone/app/vocabularies/catalog.py",
    "plone/app/vocabularies/configure.zcml",
    "plone/restapi/indexers.py",
    "plone/restapi/indexers.zcml",
    "plone/restapi/interfaces.py",
    "plone/restapi/search/handler.py",
    "plone/restapi/services/relations/get.py",
}
#: Known files of one series only.
SERIES_ONLY = {
    "6.0": {"Products/CMFPlone/skins/plone_scripts/queryCatalog.py"},
}

SUFFIXES = {".py", ".pt", ".zcml", ".xml", ".txt", ".cpy"}
SKIP = re.compile(
    r"(/tests?/|/testing|/upgrades?/|/locales?/|/static/|/i18n/|/browser/static)"
)


def site_packages() -> Path:
    import Products.CMFPlone

    return Path(Products.CMFPlone.__file__).resolve().parents[2]


def mentioning() -> set[str]:
    root = site_packages()
    found = set()
    for top in ("plone", "Products"):
        for path in (root / top).rglob("*"):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            relative = path.relative_to(root).as_posix()
            if SKIP.search("/" + relative):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "SearchableText" in text:
                found.add(relative)
    return found


def test_no_unlisted_file_mentions_searchabletext() -> None:
    version = importlib.metadata.version("Products.CMFPlone")
    series = ".".join(version.split(".")[:2])
    expected = KNOWN | SERIES_ONLY.get(series, set())
    unlisted = sorted(mentioning() - expected)
    assert not unlisted, (
        "These files mention SearchableText and are not in the list of entry "
        "points: check how each passes the text to the catalog, then add "
        "them to this test (a new Plone release can add entry points): "
        f"{unlisted}"
    )
