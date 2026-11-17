from __future__ import annotations

from pathlib import Path

import pytest

from collective.lancedb.config import ROLE_ENV
from collective.lancedb.config import URI_ENV
from collective.lancedb.config import ConfigurationError
from collective.lancedb.config import Role
from collective.lancedb.config import load_settings

HOME = Path("/srv/zope/var")


def test_defaults_are_writer_and_no_uri() -> None:
    settings = load_settings({}, client_home=HOME)
    assert settings.role is Role.WRITER
    assert settings.uri is None
    assert settings.client_home == HOME


@pytest.mark.parametrize(
    ("value", "role"),
    [("writer", Role.WRITER), (" reader ", Role.READER), ("none", Role.NONE)],
)
def test_roles(value: str, role: Role) -> None:
    assert load_settings({ROLE_ENV: value}, client_home=HOME).role is role


@pytest.mark.parametrize("value", ["Writer", "active", "", "read only"])
def test_misspelt_role_stops_the_start(value: str) -> None:
    with pytest.raises(ConfigurationError):
        load_settings({ROLE_ENV: value}, client_home=HOME)


def test_absolute_uri_is_used() -> None:
    settings = load_settings({URI_ENV: " /data/lancedb "}, client_home=HOME)
    assert settings.uri == Path("/data/lancedb")


@pytest.mark.parametrize(
    "value", ["s3://bucket/db", "gs://bucket", "file:///data/lancedb", "data/lancedb"]
)
def test_uri_must_be_an_absolute_local_path(value: str) -> None:
    with pytest.raises(ConfigurationError):
        load_settings({URI_ENV: value}, client_home=HOME)


def test_use_settings_replaces_and_restores() -> None:
    from collective.lancedb.config import current_settings
    from collective.lancedb.config import use_settings

    outer = load_settings({ROLE_ENV: "reader"}, client_home=HOME)
    inner = load_settings({ROLE_ENV: "none"}, client_home=HOME)
    with use_settings(outer):
        with use_settings(inner):
            assert current_settings().role is Role.NONE
        assert current_settings().role is Role.READER
