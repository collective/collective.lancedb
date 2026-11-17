"""The documents table: its schema, its indexes and its name.

One table per Plone site, all in the same LanceDB directory. A row is one
document; deleted documents stay as tombstones (``is_deleted``) so that a
late write of an older generation can be recognised and dropped.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType

import pyarrow as pa

from collective.lancedb.backend.interfaces import TableName

SCHEMA_VERSION = "documents-1"

TIMESTAMP = pa.timestamp("us", tz="UTC")

DOCUMENTS_SCHEMA = pa.schema(
    [
        pa.field("site_id", pa.string(), nullable=False),
        pa.field("uid", pa.string(), nullable=False),
        pa.field("generation", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("description", pa.string(), nullable=True),
        pa.field("body", pa.string(), nullable=False),
        pa.field("allowed_roles_and_users", pa.list_(pa.string()), nullable=False),
        pa.field("effective", TIMESTAMP, nullable=True),
        pa.field("expires", TIMESTAMP, nullable=True),
        pa.field("is_deleted", pa.bool_(), nullable=False),
        pa.field("indexed_at", TIMESTAMP, nullable=False),
    ]
)

#: The columns an ACL update may change (with ``generation`` and
#: ``indexed_at``). Text columns are never among them.
FILTER_COLUMN_NAMES: tuple[str, ...] = (
    "allowed_roles_and_users",
    "effective",
    "expires",
)


@dataclass(frozen=True)
class DerivedColumn:
    """A column computed from another one each time a row is written."""

    source: str
    transform: Callable[[str | None], str | None]
    type: pa.DataType = field(default_factory=pa.string)


#: Derived columns by name. Empty until the full-text search adds its own.
DERIVED_COLUMNS: Mapping[str, DerivedColumn] = MappingProxyType({})


@dataclass(frozen=True)
class IndexSpec:
    """One index of the documents table."""

    column: str
    kind: str  # "BTREE", "LABEL_LIST" (and "FTS" once full-text search adds it)
    options: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))


#: The indexes, created in this order for the columns that have none yet.
INDEX_PLAN: tuple[IndexSpec, ...] = (
    IndexSpec("uid", "BTREE"),
    IndexSpec("allowed_roles_and_users", "LABEL_LIST"),
)

TABLE_PREFIX = "documents__"

_TABLE_KEY_MAX = 40
_NOT_KEY_CHARS = re.compile(r"[^a-z0-9]+")


def table_schema() -> pa.Schema:
    """``DOCUMENTS_SCHEMA`` with the derived columns."""
    schema = DOCUMENTS_SCHEMA
    for name, derived in DERIVED_COLUMNS.items():
        schema = schema.append(pa.field(name, derived.type, nullable=True))
    return schema


def table_key(site_id: str) -> str:
    """The part of a table name that stands for ``site_id``.

    The readable part alone could be the same for two sites (``/a-b`` and
    ``/a_b``), so a hash of the whole site id follows it.
    """
    if not site_id:
        raise ValueError("site_id must not be empty")
    readable = _NOT_KEY_CHARS.sub("_", site_id.lower()).strip("_")
    readable = readable[:_TABLE_KEY_MAX].rstrip("_")
    digest = hashlib.sha256(site_id.encode("utf-8")).hexdigest()[:8]
    return f"{readable}_{digest}" if readable else digest


def documents_table_name(site_id: str) -> TableName:
    """The name of the documents table of ``site_id``."""
    return TableName(f"{TABLE_PREFIX}{table_key(site_id)}")
