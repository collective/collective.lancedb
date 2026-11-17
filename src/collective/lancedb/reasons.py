"""The reasons a search reports, shared by every search path.

A reason is a string constant. Its kind tells the entrances how to answer:
the search is not available (availability), the caller sent something it
must not (caller), the query cannot be read (syntax), the answer comes with
a note (notice), or the site does not offer that mode (not_offered).
"""

from __future__ import annotations

from typing import Literal

from collective.lancedb.backend.errors import BackendDisabled
from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.backend.errors import ForkedAfterOpen
from collective.lancedb.backend.errors import SchemaMismatch
from collective.lancedb.backend.errors import TableMissing
from collective.lancedb.maintenance.manifest import ManifestBroken
from collective.lancedb.store import StoreMisconfigured

ROLE_NONE = "role_none"
NOT_BUILT = "not_built"
BUILD_FAILED = "build_failed"
STORE_MISCONFIGURED = "store_misconfigured"
FORKED_AFTER_OPEN = "forked_after_open"
LANCE_UNAVAILABLE = "lance_unavailable"
INDEX_NOT_REPLACED = "index_not_replaced"
LANCE_ERROR = "lance_error"
INCOMPLETE = "incomplete"
LANCE_TIMEOUT = "lance_timeout"
ACL_UNREADABLE = "acl_unreadable"
PARSE_ERROR = "parse_error"
UNSUPPORTED_SYNTAX = "unsupported_syntax"
STALE_INDEX = "stale_index"
#: The table's columns differ from the code's (a rebuild or a restart is due).
MANIFEST_MISMATCH = "manifest_mismatch"
VECTOR_NOT_INSTALLED = "vector_not_installed"
VECTOR_DISABLED = "vector_disabled"
#: Vector and hybrid search only: the chunks are not embedded yet.
CHUNKS_NOT_BUILT = "chunks_not_built"
#: The stored vectors were made with another model or chunker.
MODEL_MISMATCH = "model_mismatch"
#: The process cannot embed: no thread count, or the model cannot be loaded.
EMBEDDING_UNAVAILABLE = "embedding_unavailable"
#: The search text has more tokens than the embedding model takes.
QUERY_TOO_LONG = "query_too_long"

AVAILABILITY: frozenset[str] = frozenset(
    {
        ROLE_NONE,
        NOT_BUILT,
        BUILD_FAILED,
        STORE_MISCONFIGURED,
        FORKED_AFTER_OPEN,
        LANCE_UNAVAILABLE,
        INDEX_NOT_REPLACED,
        LANCE_ERROR,
        INCOMPLETE,
        LANCE_TIMEOUT,
        MANIFEST_MISMATCH,
        CHUNKS_NOT_BUILT,
        MODEL_MISMATCH,
        EMBEDDING_UNAVAILABLE,
        QUERY_TOO_LONG,
    }
)
CALLER: frozenset[str] = frozenset({ACL_UNREADABLE})
SYNTAX: frozenset[str] = frozenset({PARSE_ERROR, UNSUPPORTED_SYNTAX})
NOTICE: frozenset[str] = frozenset({STALE_INDEX})
NOT_OFFERED: frozenset[str] = frozenset({VECTOR_NOT_INSTALLED, VECTOR_DISABLED})

Kind = Literal["availability", "caller", "syntax", "notice", "not_offered"]


def kind(reason: str) -> Kind:
    """The kind of ``reason``; a reason this version does not know is
    treated as the search being unavailable."""
    if reason in CALLER:
        return "caller"
    if reason in SYNTAX:
        return "syntax"
    if reason in NOTICE:
        return "notice"
    if reason in NOT_OFFERED:
        return "not_offered"
    return "availability"


def reason_for_error(exc: BaseException) -> str:
    """The reason to report for a backend error.

    The subclasses of ``BackendUnavailable`` are checked before it: a store
    that is misconfigured or a process forked after opening does not get
    better by waiting. A ``ConflictError`` must never be passed here: it is
    left to the transaction's retry.
    """
    if isinstance(exc, BackendDisabled):
        return ROLE_NONE
    if isinstance(exc, StoreMisconfigured):
        return STORE_MISCONFIGURED
    if isinstance(exc, ForkedAfterOpen):
        return FORKED_AFTER_OPEN
    # A manifest that cannot be read never falls back to the first table.
    if isinstance(
        exc, BackendUnavailable | TableMissing | SchemaMismatch | ManifestBroken
    ):
        return LANCE_UNAVAILABLE
    # BackendReadError, any other BackendError and anything else.
    return LANCE_ERROR
