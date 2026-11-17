"""Settings read from the environment, once per process.

- ``COLLECTIVE_LANCEDB_ROLE``: ``writer`` (the default), ``reader`` or
  ``none``.
- ``COLLECTIVE_LANCEDB_URI``: the absolute local path of the LanceDB
  directory; ``<client home>/lancedb`` by default.

A misspelt role stops the start-up: falling back to ``writer`` would add a
writer by mistake, and ``none`` would empty every search. Only local paths
are accepted; object stores and relative paths are refused.

Several ZEO clients on one host must all name the same URI: their client
homes differ, so the default would give each its own directory.

This module imports neither Plone nor Zope at import time.
"""

from __future__ import annotations

import enum
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ROLE_ENV = "COLLECTIVE_LANCEDB_ROLE"
URI_ENV = "COLLECTIVE_LANCEDB_URI"

DEFAULT_DIRECTORY_NAME = "lancedb"


class ConfigurationError(Exception):
    """The settings are wrong; the process must not start with them."""


class Role(enum.Enum):
    #: Competes for the lease; writes while holding it, waits otherwise.
    WRITER = "writer"
    #: Searches through a read-only backend; never writes.
    READER = "reader"
    #: Neither searches nor writes.
    NONE = "none"


@dataclass(frozen=True)
class Settings:
    role: Role
    uri: Path


def _role(value: str | None) -> Role:
    if value is None:
        return Role.WRITER
    cleaned = value.strip()
    try:
        return Role(cleaned)
    except ValueError:
        names = ", ".join(role.value for role in Role)
        raise ConfigurationError(f"{ROLE_ENV} must be one of {names}") from None


def _uri(value: str | None, client_home: Path) -> Path:
    if value is None or not value.strip():
        return client_home / DEFAULT_DIRECTORY_NAME
    cleaned = value.strip()
    if "://" in cleaned:
        raise ConfigurationError(
            f"{URI_ENV} must be a local directory: object stores and URLs are "
            "not supported"
        )
    path = Path(cleaned)
    if not path.is_absolute():
        raise ConfigurationError(f"{URI_ENV} must be an absolute path")
    return path


def load_settings(environ: Mapping[str, str], *, client_home: Path) -> Settings:
    """The settings in ``environ``; ``client_home`` gives the default URI."""
    return Settings(
        role=_role(environ.get(ROLE_ENV)),
        uri=_uri(environ.get(URI_ENV), client_home),
    )


def _client_home() -> Path:
    from App.config import getConfiguration

    return Path(getConfiguration().clienthome)


_current: Settings | None = None


def current_settings() -> Settings:
    """The settings of this process, read on first use."""
    global _current
    if _current is None:
        _current = load_settings(os.environ, client_home=_client_home())
    return _current


def reset_settings() -> None:
    """Forget the settings read so far (for tests)."""
    global _current
    _current = None
