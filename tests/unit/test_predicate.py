from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any

import pytest

from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import ActiveAt
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.predicate import compile_predicate
from collective.lancedb.backend.predicate import predicate_matches
from collective.lancedb.backend.predicate import quote_literal

NOW = datetime(2026, 4, 11, tzinfo=UTC)
SITE = "/sites/My-Site"


def test_predicate_requires_site_acl_and_dates() -> None:
    with pytest.raises(TypeError):
        Predicate(site_id=SITE)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Predicate(site_id=SITE, acl=UNRESTRICTED)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        Predicate(site_id="", acl=UNRESTRICTED, dates=ANY_TIME)
    with pytest.raises(TypeError):
        Predicate(site_id=SITE, acl=None, dates=ANY_TIME)  # type: ignore[arg-type]


def test_empty_tokens_are_rejected() -> None:
    with pytest.raises(ValueError):
        Tokens(())


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError):
        ActiveAt(datetime(2026, 4, 11))


def test_empty_uids_compile_to_false() -> None:
    where = compile_predicate(
        Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME, uids=())
    )
    assert where.endswith(" AND false")


def test_quote_literal_doubles_single_quotes() -> None:
    assert quote_literal("it's") == "'it''s'"
    assert quote_literal("a\\b") == "'a\\b'"


@pytest.mark.parametrize(
    ("acl", "dates"),
    [
        (UNRESTRICTED, ANY_TIME),
        (Tokens(("Anonymous",)), ActiveAt(NOW)),
    ],
)
def test_compiled_filter_always_has_site_and_not_deleted(acl: Any, dates: Any) -> None:
    where = compile_predicate(Predicate(site_id=SITE, acl=acl, dates=dates))
    assert where.startswith(f"site_id = '{SITE}' AND is_deleted = false")


def test_unrestricted_omits_only_the_acl_clause() -> None:
    restricted = compile_predicate(
        Predicate(site_id=SITE, acl=Tokens(("a", "b")), dates=ActiveAt(NOW))
    )
    unrestricted = compile_predicate(
        Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ActiveAt(NOW))
    )
    acl_clause = "array_has_any(allowed_roles_and_users, ['a', 'b'])"
    assert acl_clause in restricted
    assert unrestricted == restricted.replace(f" AND {acl_clause}", "")


def test_any_time_omits_only_the_date_clauses() -> None:
    timed = compile_predicate(
        Predicate(site_id=SITE, acl=Tokens(("a",)), dates=ActiveAt(NOW))
    )
    untimed = compile_predicate(
        Predicate(site_id=SITE, acl=Tokens(("a",)), dates=ANY_TIME)
    )
    stamp = "timestamp '2026-04-11T00:00:00.000000+00:00'"
    dates = (
        f" AND (effective IS NULL OR effective <= {stamp})"
        f" AND (expires IS NULL OR expires > {stamp})"
    )
    assert dates in timed
    assert untimed == timed.replace(dates, "")


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "site_id": SITE,
        "uid": "u1",
        "is_deleted": False,
        "allowed_roles_and_users": ["Anonymous"],
        "effective": None,
        "expires": None,
    }
    row.update(overrides)
    return row


def test_matches_evaluates_every_clause() -> None:
    predicate = Predicate(
        site_id=SITE, acl=Tokens(("Anonymous",)), dates=ActiveAt(NOW), uids=("u1",)
    )
    assert predicate_matches(predicate, _row())
    assert not predicate_matches(predicate, _row(site_id="/other"))
    assert not predicate_matches(predicate, _row(is_deleted=True))
    assert not predicate_matches(predicate, _row(allowed_roles_and_users=["x"]))
    assert not predicate_matches(predicate, _row(uid="u2"))
    assert predicate_matches(predicate, _row(effective=NOW))
    assert not predicate_matches(predicate, _row(expires=NOW))


def test_timestamp_literal_is_utc_with_microseconds() -> None:
    from datetime import timedelta
    from datetime import timezone

    from collective.lancedb.backend.predicate import timestamp_literal

    tokyo = timezone(timedelta(hours=9))
    value = datetime(2026, 4, 11, 9, 0, 0, 123, tzinfo=tokyo)
    assert timestamp_literal(value) == "timestamp '2026-04-11T00:00:00.000123+00:00'"
    with pytest.raises(ValueError):
        timestamp_literal(datetime(2026, 4, 11))
