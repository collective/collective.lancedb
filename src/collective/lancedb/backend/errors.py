"""Errors raised by the backends.

A backend never lets a raw lancedb or lance exception out: it wraps it in
one of these types and keeps the original as ``__cause__``. Messages may name
a table, a version or a type, but never document text, uids or ACL values:
they end up in logs and status reports, which are read before authorization.

Mistakes in the input (a uid twice in one batch, a malformed generation, a
naive datetime, an empty site id) are ``ValueError``.
"""

from __future__ import annotations


class BackendError(Exception):
    """Base class of every backend error."""


class BackendUnavailable(BackendError):
    """lancedb cannot be imported, or the directory cannot be opened."""


class BackendDisabled(BackendError):
    """The process has the role ``none``: it has no backend."""


class TableMissing(BackendError):
    """The table does not exist (reads and writes never create it)."""


class SchemaMismatch(BackendError):
    """An existing table has columns other than the expected schema."""


class WriteStopped(BackendError):
    """The writer may no longer write (its lease or keepalive was lost):
    the write was not begun."""


class ReadOnlyError(BackendError):
    """A write was attempted through a read-only backend."""


class BackendReadError(BackendError):
    """A read still failed after refreshing the table and retrying once."""


class ForkedAfterOpen(BackendUnavailable):
    """This process was forked from one that had opened LanceDB.

    LanceDB is not used in such a child: reopening it there hung or failed
    in tests. Processes forked before LanceDB was opened open it themselves.
    """
