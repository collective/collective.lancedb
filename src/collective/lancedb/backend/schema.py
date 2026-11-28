"""The documents and chunks tables: their schemas, indexes and names.

One documents table per Plone site, all in the same LanceDB directory. A
row is one document; deleted documents stay as tombstones (``is_deleted``)
so that a late write of an older generation can be recognised and dropped.

A site with vector search also has one chunks table: a row is one chunk of
a document's body with its vector. It holds no text and no tombstones; a
key of its text and model lets the worker use the vector again.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from types import MappingProxyType

import pyarrow as pa

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.interfaces import TableShape
from collective.lancedb.text.normalize import normalize_for_match

#: Raised when the columns of the documents table change. Tables made with
#: another version are refused (SchemaMismatch) and rebuilt; there is no
#: migration of the documents table before the first release. (The chunks
#: table has one column added in place: ``CHUNK_KEY_FIELD``.)
SCHEMA_VERSION = "documents-3"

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
        #: The version of the body this row holds, and the contract number
        #: of the code that extracted it. Null on a tombstone and
        #: on rows written before the columns existed.
        pa.field("body_version", pa.int64(), nullable=True),
        pa.field("body_contract", pa.int32(), nullable=True),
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
    #: Called with the source value; a null source stays null.
    transform: Callable[[str], str]

    def compute(self, value: str | None) -> str | None:
        return None if value is None else self.transform(value)

    type: pa.DataType = field(default_factory=pa.string)


#: Derived columns by name: normalized copies of the text for the full-text
#: indexes. One column holds one full-text index, so the title and the
#: description have a copy for the ICU index and one for the ngram index.
#: The values go through the same normalization as the leaves of a query.
DERIVED_COLUMNS: Mapping[str, DerivedColumn] = MappingProxyType(
    {
        "title_icu": DerivedColumn("title", normalize_for_match),
        "description_icu": DerivedColumn("description", normalize_for_match),
        "body_icu": DerivedColumn("body", normalize_for_match),
        "title_ng": DerivedColumn("title", normalize_for_match),
        "description_ng": DerivedColumn("description", normalize_for_match),
    }
)


@dataclass(frozen=True)
class IndexSpec:
    """One index of the documents table."""

    column: str
    kind: str  # "BTREE", "LABEL_LIST" or "FTS"
    options: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))


_ICU_OPTIONS: Mapping[str, object] = MappingProxyType(
    {
        "base_tokenizer": "icu",
        "max_token_length": 255,
        "lower_case": True,
        "ascii_folding": True,
        # Phrase queries need the positions.
        "with_position": True,
        "stem": False,
        "remove_stop_words": False,
    }
)
_NGRAM_OPTIONS: Mapping[str, object] = MappingProxyType(
    {
        "base_tokenizer": "ngram",
        "ngram_min_length": 2,
        "ngram_max_length": 3,
        "prefix_only": False,
        "lower_case": True,
        "ascii_folding": True,
        "with_position": True,
        "stem": False,
        # Stop words would remove two-character grams.
        "remove_stop_words": False,
    }
)

#: The indexes, created in this order for the columns that have none yet.
#: The options of an "FTS" index are the keyword arguments of LanceDB's
#: full-text index configuration.
INDEX_PLAN: tuple[IndexSpec, ...] = (
    IndexSpec("uid", "BTREE"),
    IndexSpec("allowed_roles_and_users", "LABEL_LIST"),
    IndexSpec("title_icu", "FTS", _ICU_OPTIONS),
    IndexSpec("description_icu", "FTS", _ICU_OPTIONS),
    IndexSpec("body_icu", "FTS", _ICU_OPTIONS),
    IndexSpec("title_ng", "FTS", _NGRAM_OPTIONS),
    IndexSpec("description_ng", "FTS", _NGRAM_OPTIONS),
)

TABLE_PREFIX = "documents__"

_TABLE_KEY_MAX = 40
_NOT_KEY_CHARS = re.compile(r"[^a-z0-9]+")


#: The dates searches may take a range of, besides ``effective``: the last
#: columns of both tables. A table made before them gets them in place, at
#: the end; until then a row is read without them (as no date).
DATE_FIELDS: tuple[pa.Field, ...] = (
    pa.field("created", TIMESTAMP, nullable=True),
    pa.field("modified", TIMESTAMP, nullable=True),
)
DATE_COLUMN_NAMES: tuple[str, ...] = tuple(field.name for field in DATE_FIELDS)


def table_schema() -> pa.Schema:
    """``DOCUMENTS_SCHEMA`` with the derived columns, then the dates."""
    schema = table_schema_before_dates()
    for date in DATE_FIELDS:
        schema = schema.append(date)
    return schema


def table_schema_before_dates() -> pa.Schema:
    """The documents table as made before the dates: the one older shape
    that is taken as it is and given them."""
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


#: Tables after the first carry their number: ``documents__<key>__t<seq>``.
_SEQ_SUFFIX = re.compile(r"__t([1-9][0-9]*)")


def documents_table_name(site_id: str, seq: int = 1) -> TableName:
    """The name of documents table number ``seq`` of ``site_id``.

    Table 1 keeps the plain name, so a site that never rebuilt needs no
    move. The name holds no state: which number is in use is recorded
    elsewhere.
    """
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError("seq must be an integer of 1 or more")
    name = f"{TABLE_PREFIX}{table_key(site_id)}"
    return TableName(name if seq == 1 else f"{name}__t{seq}")


def documents_table_seq(name: str, site_id: str) -> int | None:
    """The number of ``name`` if it is a documents table of ``site_id``.

    The whole name must have the form; a prefix is not enough, since the
    key of another site may start with this site's key.
    """
    base = f"{TABLE_PREFIX}{table_key(site_id)}"
    if name == base:
        return 1
    if not name.startswith(base):
        return None
    found = _SEQ_SUFFIX.fullmatch(name, len(base))
    if found is None:
        return None
    seq = int(found.group(1))
    return seq if seq >= 2 else None


# -- chunks ---------------------------------------------------------------------

CHUNKS_TABLE_PREFIX = "chunks__"

#: The indexes of a chunks table. No full-text index (there is no text) and
#: no vector index: every row that passes the filter is compared.
CHUNKS_INDEX_PLAN: tuple[IndexSpec, ...] = (
    IndexSpec("uid", "BTREE"),
    IndexSpec("allowed_roles_and_users", "LABEL_LIST"),
)


def chunks_table_name(site_id: str) -> TableName:
    """The name of the chunks table of ``site_id``.

    It carries no number: rebuilding the documents table does not touch the
    chunks, whose rows name documents by uid and generation.
    """
    return TableName(f"{CHUNKS_TABLE_PREFIX}{table_key(site_id)}")


#: The key of a chunk row's text and of the model that made its vector
#: (``vector.reuse``); null when it is not known. The last column: a table
#: made before it was added gets it in place, at the end.
CHUNK_KEY_FIELD = pa.field("embedding_key", pa.string(), nullable=True)


def chunks_schema(dimension: int) -> pa.Schema:
    """The schema of a chunks table for vectors of ``dimension`` values.

    The filter columns are taken from the documents schema, so a filter
    means the same on both tables.
    """
    schema = chunks_schema_before_dates(dimension)
    for date in DATE_FIELDS:
        schema = schema.append(date)
    return schema


def chunks_schema_before_dates(dimension: int) -> pa.Schema:
    """A chunks table made with the key column, before the dates: one of
    the two older shapes given the missing columns in place."""
    return chunks_schema_without_key(dimension).append(CHUNK_KEY_FIELD)


def chunks_schema_without_key(dimension: int) -> pa.Schema:
    """A chunks table made before the key column: the other older shape."""
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 1:
        raise ValueError("dimension must be an integer of 1 or more")
    return pa.schema(
        [
            pa.field("site_id", pa.string(), nullable=False),
            pa.field("uid", pa.string(), nullable=False),
            #: The generation of the document row whose body was embedded.
            pa.field("generation", pa.string(), nullable=False),
            pa.field("chunk_index", pa.int32(), nullable=False),
            #: Character positions in the body of the document.
            pa.field("source_start", pa.int64(), nullable=False),
            pa.field("source_end", pa.int64(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), dimension), nullable=False),
            *(DOCUMENTS_SCHEMA.field(name) for name in FILTER_COLUMN_NAMES),
            #: Copied from the document row the chunks were made from.
            DOCUMENTS_SCHEMA.field("body_version"),
            DOCUMENTS_SCHEMA.field("body_contract"),
            #: The number of rows of the chunk set this row belongs to.
            pa.field("chunk_total", pa.int32(), nullable=True),
        ]
    )


# -- vector cache -----------------------------------------------------------------

CACHE_TABLE_PREFIX = "vector_cache__"

#: The schema metadata key that holds the fingerprint of a cache table.
CACHE_METADATA_KEY = b"collective.lancedb.vector_cache"

#: A cache key: the sha256 of a chunk's text, as 64 lower-case hex digits.
CACHE_KEY_RE = re.compile(r"[0-9a-f]{64}")

#: The part of the fingerprint hash a cache table name carries.
CACHE_NAME_DIGITS = 32

_CACHE_NAME_RE = re.compile(rf"{CACHE_TABLE_PREFIX}[0-9a-f]{{{CACHE_NAME_DIGITS}}}")

CACHE_INDEX_PLAN: tuple[IndexSpec, ...] = (IndexSpec("text_sha256", "BTREE"),)


def cache_table_name(fingerprint_hash: str) -> TableName:
    """The name of the cache table of a fingerprint (its sha256, in hex)."""
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint_hash):
        raise ValueError("a fingerprint hash is 64 lower-case hex digits")
    return TableName(f"{CACHE_TABLE_PREFIX}{fingerprint_hash[:CACHE_NAME_DIGITS]}")


def is_cache_table_name(name: str) -> bool:
    return _CACHE_NAME_RE.fullmatch(name) is not None


def cache_schema(dimension: int, metadata: bytes) -> pa.Schema:
    """The schema of a cache table: the key, the vector, and the
    fingerprint of the vectors as schema metadata. It holds no site, uid
    or permission: a row says only which vector a text has."""
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 1:
        raise ValueError("dimension must be an integer of 1 or more")
    if not metadata:
        raise ValueError("a cache table needs its fingerprint")
    return pa.schema(
        [
            pa.field("text_sha256", pa.string(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), dimension), nullable=False),
        ],
        metadata={CACHE_METADATA_KEY: metadata},
    )


# -- the shapes of a table ----------------------------------------------------------


def _columns(schema: pa.Schema) -> list[tuple[str, pa.DataType]]:
    # Names, types and order; nullability is not compared.
    return [(field.name, field.type) for field in schema]


def table_shape(
    found: pa.Schema, current: pa.Schema, older: Sequence[pa.Schema]
) -> TableShape:
    """``current`` when ``found`` has the columns of ``current``, ``older``
    when it has those of one of the known older shapes, ``other`` else."""
    columns = _columns(found)
    if columns == _columns(current):
        return "current"
    if any(columns == _columns(shape) for shape in older):
        return "older"
    return "other"


def missing_fields(found: pa.Schema, current: pa.Schema) -> pa.Schema:
    """The columns an older shape lacks: those after its own, at the end."""
    return pa.schema(list(current)[len(found) :])


def chunk_shapes_before(dimension: int) -> tuple[pa.Schema, ...]:
    """The older shapes of a chunks table that are brought up to date."""
    return (chunks_schema_without_key(dimension), chunks_schema_before_dates(dimension))


def chunk_table_shape(found: pa.Schema, dimension: int) -> TableShape:
    return table_shape(found, chunks_schema(dimension), chunk_shapes_before(dimension))


def document_table_shape(found: pa.Schema) -> TableShape:
    return table_shape(found, table_schema(), (table_schema_before_dates(),))
