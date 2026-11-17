"""Declared answers under plone.app.caching with a caching proxy (OQ-06b-7)."""

from __future__ import annotations

import re
from urllib.parse import quote

import pytest
import transaction
from plone.app.testing import applyProfile

from collective.lancedb.declare import HEADER

from .conftest import Site
from .entries import html_ids

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

COLLECTION_RESULT = re.compile(r'href="[^"]*/(pub\d)" class="contenttype-document')


@pytest.fixture
def cached(site: Site) -> Site:
    from plone.registry.interfaces import IRegistry
    from zope.component import getUtility

    # Content views go to the shared cache, as in a site behind a proxy.
    applyProfile(site.portal, "plone.app.caching:default")
    applyProfile(site.portal, "plone.app.caching:with-caching-proxy")
    getUtility(IRegistry)["plone.caching.interfaces.ICacheSettings.enabled"] = True
    transaction.commit()
    return site


def results(path: str, html: str) -> list[str]:
    """The ids in the page's results (not the navigation)."""
    if path == "collection":
        return sorted(set(COLLECTION_RESULT.findall(html)))
    return html_ids(html)


def page_path(site: Site, entry: str) -> str:
    if entry == "1":
        return f"@@search?SearchableText={quote('kumquat')}"
    site.portal["collection"].query = [
        {
            "i": "SearchableText",
            "o": "plone.app.querystring.operation.string.contains",
            "v": "kumquat",
        }
    ]
    transaction.commit()
    return "collection"


def open_page(site: Site, path: str) -> object:
    browser = site.browser()
    # The publisher answers a cache hit, as it does in production.
    browser.handleErrors = True
    browser.open(f"{site.portal.absolute_url()}/{path}")
    return browser


@pytest.mark.parametrize("entry", ["1", "5"])
def test_no_store_survives_plone_app_caching(cached: Site, entry: str) -> None:
    cached.match("pub2")
    path = page_path(cached, entry)
    cached.marker("not_built")
    declared = open_page(cached, path)
    assert "not_built" in declared.headers[HEADER]
    # The caching operation rewrites Cache-Control; no-store is put back.
    assert "no-store" in declared.headers["Cache-Control"]
    assert results(path, str(declared.contents)) == []


@pytest.mark.parametrize("how", ["build_finished", "mark_ready"])
def test_declared_answer_is_not_kept_in_the_ram_cache(cached: Site, how: str) -> None:
    from zope.component.hooks import getSite
    from zope.component.hooks import setSite

    from collective.lancedb.catalog import build
    from collective.lancedb.indexing.events import BuildFinished
    from collective.lancedb.site import site_id_of

    cached.match("pub2")
    path = page_path(cached, "5")
    cached.marker("building")
    declared = open_page(cached, path)
    assert "not_built" in declared.headers[HEADER]
    # The index becomes ready the way it does in production.
    transaction.begin()
    previous = getSite()
    setSite(cached.portal)
    try:
        if how == "build_finished":
            build.on_build_finished(BuildFinished(site_id_of(cached.portal)))
        else:
            build.mark_ready(cached.portal, now=1)
    finally:
        setSite(previous)
    transaction.commit()
    normal = open_page(cached, path)
    assert HEADER not in normal.headers
    assert results(path, str(normal.contents)) == ["pub2"]


def test_search_page_is_never_kept_in_the_ram_cache(cached: Site) -> None:
    # SearchableText is one of plone.app.caching's cache-stop variables.
    cached.match("pub2")
    path = page_path(cached, "1")
    cached.marker("not_built")
    open_page(cached, path)
    cached.marker("ready")
    normal = open_page(cached, path)
    assert HEADER not in normal.headers
    assert results(path, str(normal.contents)) == ["pub2"]
