"""Which rows a search may use: the current body versions.

A row of the documents or the chunks table holds a body together with the
version that body had, and the contract number of the code that extracted
it. A search uses a row only when both are the ones that hold now, in the
request's ZODB snapshot. Every path that reads rows to match or to show
them checks each row this way before it puts rows of one document
together: a duplicated row of an older body is then never what a match or
a snippet comes from.

This hides rows; it brings nothing back. A document whose rows are all of
another body is out of the search until its rows are written again: by
the queue's next tick after an edit, by the periodic reconciliation
(``indexing.reconcile``), by the comparison of the vectors, or by an
administrator's retry or rebuild.

This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ZODB.POSException import ConflictError


class VersionsUnreadable(Exception):
    """The current versions cannot be read: no row may be used."""


@dataclass(frozen=True)
class CurrentVersions:
    #: uid -> current body version (the outbox's tree, read lazily).
    versions: Mapping[str, int]
    #: The contract number rows must carry.
    contract: int

    def accepts(self, uid: str, version: int | None, contract: int | None) -> bool:
        """Whether a row of ``uid`` with ``version`` and ``contract`` may be
        used. A missing value on either side never matches."""
        if version is None or contract is None or contract != self.contract:
            return False
        try:
            found = self.versions.get(uid)
        except ConflictError:
            raise
        except Exception as exc:
            # A bucket that cannot be loaded: refuse the whole search
            # rather than answer from the rows read so far.
            raise VersionsUnreadable(type(exc).__name__) from exc
        return found is not None and found == version


def current_versions(site: Any) -> CurrentVersions:
    """The current versions of ``site`` in this transaction's snapshot.

    The contract is the larger of the site's number and this code's: code
    that raised it hides the older rows from the start, and the site's
    number, raised by an upgrade step, hides them from older code too.
    """
    from collective.lancedb.indexing.outbox import get_outbox
    from collective.lancedb.indexing.versions import BODY_CONTRACT

    try:
        outbox = get_outbox(site)
        versions = None if outbox is None else outbox.body_versions
        required = 0 if outbox is None else int(outbox.required_body_contract)
    except ConflictError:
        raise
    except Exception as exc:
        raise VersionsUnreadable(type(exc).__name__) from exc
    if versions is None:
        # No outbox, or one made before the versions existed.
        raise VersionsUnreadable("no versions")
    return CurrentVersions(versions=versions, contract=max(required, BODY_CONTRACT))
