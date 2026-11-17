"""@lancedb-search and portal_catalog find the same documents (real LanceDB)."""

from __future__ import annotations

import json
from typing import Any

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.testing.zope import Browser

from ..catalog.test_end_to_end import World

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


def rest_uids(world: World, text: str, size: int) -> list[str]:
    found: list[str] = []
    start = 0
    while True:
        browser = Browser(world.portal.aq_parent)
        browser.handleErrors = False
        browser.addHeader(
            "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
        )
        browser.addHeader("Accept", "application/json")
        browser.open(
            f"{world.portal.absolute_url()}/@lancedb-search"
            f"?q={text}&b_start={start}&b_size={size}&snippet=0"
        )
        data: dict[str, Any] = json.loads(browser.contents)
        found.extend(item["UID"] for item in data["items"])
        if not data["has_more"]:
            return found
        start += size


def test_same_hits_as_the_catalog_path_with_real_lancedb(world: World) -> None:
    words = ["kumquat", "zebra", "plum"]
    for n in range(30):
        title = f"{words[n % 3]} item {n} " + (words[(n + 1) % 3] if n % 4 else "")
        world.document(f"d{n}", title, publish=n % 5 != 0)
    world.tick_until("ready")
    world.drain()
    transaction.begin()
    for text in ["kumquat", "zebra plum", "item", "nosuchword", "kumquat OR plum"]:
        catalog = [
            brain.UID for brain in world.portal.portal_catalog(SearchableText=text)
        ]
        rest = rest_uids(world, text.replace(" ", "+"), 7)
        assert set(rest) == set(catalog), text
        assert len(rest) == len(catalog)
        if text != "nosuchword":
            assert catalog, text
