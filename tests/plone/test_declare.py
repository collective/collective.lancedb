"""Declaring reasons during a request: the header and the request's record."""

from __future__ import annotations

from typing import Any

import pytest
from zope.globalrequest import getRequest
from zope.globalrequest import setRequest

from collective.lancedb.declare import HEADER
from collective.lancedb.declare import declare
from collective.lancedb.declare import declared

pytestmark = pytest.mark.plone


@pytest.fixture
def request_(integration: Any) -> Any:
    request = integration["request"]
    previous = getRequest()
    setRequest(request)
    yield request
    setRequest(previous)


def test_declare_sets_header_and_no_store(request_: Any) -> None:
    declare("not_built")
    response = request_.response
    assert response.getHeader(HEADER) == "not_built"
    assert response.getHeader("Cache-Control") == "no-store"
    assert declared(request_) == ("not_built",)


def test_same_reason_once(request_: Any) -> None:
    declare("not_built")
    declare("lance_error")
    declare("not_built")
    assert declared(request_) == ("not_built", "lance_error")
    assert request_.response.getHeader(HEADER) == "not_built,lance_error"


def test_existing_no_store_is_not_weakened(request_: Any) -> None:
    strict = "private, no-store, max-age=0"
    request_.response.setHeader("Cache-Control", strict)
    declare("stale_index")
    assert request_.response.getHeader("Cache-Control") == strict
    request_.response.setHeader("Cache-Control", "public, max-age=3600")
    declare("not_built")
    assert request_.response.getHeader("Cache-Control") == "no-store"


def test_request_without_annotations_uses_the_header(
    request_: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zope.annotation.interfaces

    def no_annotations(obj: Any) -> Any:
        raise TypeError("cannot adapt")

    monkeypatch.setattr(zope.annotation.interfaces, "IAnnotations", no_annotations)
    declare("not_built")
    declare("lance_error")
    declare("not_built")
    assert request_.response.getHeader(HEADER) == "not_built,lance_error"
    assert declared(request_) == ("not_built", "lance_error")


def test_two_sites_in_one_request(request_: Any) -> None:
    # Reasons of two sites' searches in one request share the record.
    declare("not_built")
    declare("build_failed")
    assert declared(request_) == ("not_built", "build_failed")
