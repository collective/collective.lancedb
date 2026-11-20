"""Entry 12: REST @relations with query_source, over HTTP.

An empty answer from the index is an empty list of sources; the service
then returns no relation, never every relation.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest
import transaction
from plone.app.testing import applyProfile

from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.declare import HEADER
from plone import api

from .conftest import Site

pytestmark = [
    pytest.mark.plone,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]


@pytest.fixture
def related(site: Site) -> Site:
    # Relations need intids, which plone.app.relationfield's profile sets up.
    applyProfile(site.portal, "plone.app.relationfield:default")
    portal = site.portal
    api.relation.create(
        source=portal["pub0"], target=portal["pub1"], relationship="relatedItems"
    )
    api.relation.create(
        source=portal["pub3"], target=portal["pub4"], relationship="relatedItems"
    )
    transaction.commit()
    # A relation reindexes its source, which gives it a new body version:
    # its row is written again, as the worker would.
    for name in ("pub0", "pub3"):
        site.write_row(name)
    transaction.commit()
    return site


def relations(site: Site, text: str) -> tuple[list[str], Any]:
    browser = site.browser(anonymous=False)
    browser.addHeader("Accept", "application/json")
    browser.open(
        f"{site.portal.absolute_url()}/@relations"
        f"?relation=relatedItems&query_source={quote(text)}"
    )
    data = json.loads(browser.contents)
    items = data["relations"]["relatedItems"]["items"]
    sources = sorted(item["source"]["@id"].rsplit("/", 1)[-1] for item in items)
    return sources, browser


def test_hit_comes_from_the_backend(related: Site) -> None:
    related.match("pub0")
    sources, browser = relations(related, "kumquat")
    assert sources == ["pub0"]
    assert HEADER not in browser.headers


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("not_built", "not_built"),
        ("failed", "build_failed"),
        ("error", "lance_error"),
        ("bad", "parse_error"),
    ],
)
def test_unanswerable_is_no_relation_and_declared(
    related: Site, state: str, reason: str
) -> None:
    related.match("pub0")
    text = "kumquat"
    if state in ("not_built", "failed"):
        related.marker(state)
    elif state == "error":
        related.match("pub0", error=BackendReadError("x"))
    else:
        text = "NOT kumquat"
    sources, browser = relations(related, text)
    # Not every relation: no source, no relation.
    assert sources == []
    assert reason in browser.headers[HEADER]
