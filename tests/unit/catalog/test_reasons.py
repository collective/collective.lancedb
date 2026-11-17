"""The reasons every search path reports, and the mapping of backend errors."""

from __future__ import annotations

import pytest

from collective.lancedb import reasons
from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import BackendError
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import ForkedAfterOpen
from collective.lancedb.backend.errors import ReadOnlyError
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.maintenance.manifest import ManifestBroken
from collective.lancedb.store import StoreMisconfigured

KINDS = [
    ("role_none", "availability"),
    ("not_built", "availability"),
    ("build_failed", "availability"),
    ("store_misconfigured", "availability"),
    ("forked_after_open", "availability"),
    ("lance_unavailable", "availability"),
    ("index_not_replaced", "availability"),
    ("lance_error", "availability"),
    ("incomplete", "availability"),
    ("lance_timeout", "availability"),
    ("acl_unreadable", "caller"),
    ("parse_error", "syntax"),
    ("unsupported_syntax", "syntax"),
    ("manifest_mismatch", "availability"),
    ("stale_index", "notice"),
    ("vector_not_installed", "not_offered"),
    ("vector_disabled", "not_offered"),
    ("chunks_not_built", "availability"),
    ("model_mismatch", "availability"),
    ("embedding_unavailable", "availability"),
    ("query_too_long", "availability"),
]


@pytest.mark.parametrize(("reason", "kind"), KINDS)
def test_kind_table(reason: str, kind: str) -> None:
    assert reasons.kind(reason) == kind


def test_unknown_reason_is_availability() -> None:
    assert reasons.kind("something_new") == "availability"


def test_kinds_do_not_overlap_and_cover_the_constants() -> None:
    groups = [
        reasons.AVAILABILITY,
        reasons.CALLER,
        reasons.SYNTAX,
        reasons.NOTICE,
        reasons.NOT_OFFERED,
    ]
    union: set[str] = set()
    for group in groups:
        assert not union & group
        union |= group
    assert union == {reason for reason, _ in KINDS}


def test_values_match_the_search_core() -> None:
    from collective.lancedb.text import fulltext
    from collective.lancedb.text import syntax

    assert reasons.INCOMPLETE == fulltext.INCOMPLETE
    assert reasons.LANCE_TIMEOUT == fulltext.LANCE_TIMEOUT
    assert reasons.PARSE_ERROR == syntax.PARSE_ERROR
    assert reasons.UNSUPPORTED_SYNTAX == syntax.UNSUPPORTED_SYNTAX


ERRORS: list[tuple[BaseException, str]] = [
    (BackendDisabled("x"), "role_none"),
    (StoreMisconfigured("x"), "store_misconfigured"),
    (ForkedAfterOpen("x"), "forked_after_open"),
    (ManifestBroken("x"), "lance_unavailable"),
    (BackendUnavailable("x"), "lance_unavailable"),
    (TableMissing("x"), "lance_unavailable"),
    (SchemaMismatch("x"), "lance_unavailable"),
    (BackendReadError("x"), "lance_error"),
    (ReadOnlyError("x"), "lance_error"),
    (BackendError("x"), "lance_error"),
    (RuntimeError("x"), "lance_error"),
    (KeyError("x"), "lance_error"),
]


@pytest.mark.parametrize(("error", "reason"), ERRORS, ids=lambda v: type(v).__name__)
def test_reason_for_error_table(error: BaseException, reason: str) -> None:
    assert reasons.reason_for_error(error) == reason
