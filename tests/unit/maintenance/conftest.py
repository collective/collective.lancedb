"""A stand-in for a Plone site that keeps annotations (no Plone)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from OFS.Folder import Folder
from zope.annotation.attribute import AttributeAnnotations
from zope.annotation.interfaces import IAttributeAnnotatable
from zope.component import provideAdapter
from zope.interface import alsoProvides

from collective.lancedb.maintenance import manifest

EXTRACTOR = "extract-test-1"


def make_site(name: str = "plone") -> Any:
    provideAdapter(AttributeAnnotations)
    site = Folder(name)
    alsoProvides(site, IAttributeAnnotatable)
    return site


@pytest.fixture(autouse=True)
def extractor(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The extraction version, given by the test (one item, changeable)."""
    value = [EXTRACTOR]
    monkeypatch.setattr(manifest, "extractor_version", lambda: value[0])
    yield value


@pytest.fixture
def bare_site() -> Any:
    return make_site()


@pytest.fixture
def site() -> Any:
    found = make_site()
    manifest.create_mappings(found)
    return found
