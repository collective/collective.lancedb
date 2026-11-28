"""The search page's dates reach LanceDB's candidates as the catalog
reads them, from the form a browser sends."""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pytest
from DateTime import DateTime
from zope.interface import alsoProvides
from ZPublisher.HTTPRequest import HTTPRequest

from collective.lancedb.catalog.dates import utc_like_catalog
from collective.lancedb.interfaces import ICollectiveLancedbLayer
from collective.lancedb.search.dates import DateCondition

from .conftest import Lance
from .hybrid_world import BODIES
from .hybrid_world import World

pytestmark = [pytest.mark.plone, pytest.mark.usefixtures("hybrid_login")]

#: As Plone's search page writes the date: (today - 1).ISO(), no zone.
GIVEN = "2026-11-22T10:00:45"


def form_of(query_string: str) -> dict[str, Any]:
    environ = {
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "REQUEST_METHOD": "GET",
        "QUERY_STRING": query_string,
    }
    request = HTTPRequest(BytesIO(), environ, None)
    request.processInputs()
    return dict(request.form)


def ranges_asked(lance: Lance, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    asked: list[Any] = []
    backend = lance.entrance.backend
    original = backend.search_vector

    def spy(table: Any, predicate: Any, *args: Any, **kw: Any) -> Any:
        asked.append(predicate.ranges)
        return original(table, predicate, *args, **kw)

    monkeypatch.setattr(backend, "search_vector", spy)
    return asked


def page(lance: Lance, **form: Any) -> list[str]:
    request = lance.portal.REQUEST
    alsoProvides(request, ICollectiveLancedbLayer)
    request.form.clear()
    request.form.update(form)
    view = lance.portal.restrictedTraverse("@@search")
    query = view.filter_query({})
    return [brain.getId for brain in lance.catalog.searchResults(**query)]


def test_the_forms_date_reaches_the_candidates(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(lance, monkeypatch)
    world.add(BODIES)
    world.embed()
    world.match("kw")
    asked = ranges_asked(lance, monkeypatch)
    form = form_of(
        f"SearchableText=search&effective.query:record:date={GIVEN}"
        "&effective.range:record=max"
    )
    found = page(lance, **form)
    # As the catalog reads the form's DateTime (no zone: the server's).
    instant = utc_like_catalog(DateTime(GIVEN), True)
    assert instant is not None
    expected = DateCondition("effective", (instant,), "max").date_range()
    assert asked and all(ranges == (expected,) for ranges in asked)
    # The rows have no dates: the catalog alone decides, as without the
    # range.
    monkeypatch.setattr(
        "collective.lancedb.vector.service.ranges_for", lambda *args: ()
    )
    assert page(lance, **form) == found
