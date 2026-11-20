"""The body version and the extraction contract number (spec 11).

A document's current body version is a random number that changes in the
transaction of every edit that may change its text. A row is used by a
search only when it carries that version, and the contract number readers
expect; see ``collective.lancedb.security.current``.
"""

from __future__ import annotations

import secrets

#: The extraction contract of this code: raise it with a change after which
#: rows extracted before may no longer be shown (a field left out, a
#: stricter redaction, a normalization that changes what is shown), together
#: with an upgrade step that raises the site's number. A change of quality
#: only, where the older output may still be shown, raises
#: ``EXTRACTOR_VERSION`` alone. The standard text indexers read none of the
#: workflow variables: a reindex of those leaves the body alone.
BODY_CONTRACT = 1


def new_body_version() -> int:
    """A new random body version: 63 bits, never 0."""
    return secrets.randbits(63) or 1


def contract_behind(outbox: object) -> bool:
    """Whether the site of ``outbox`` requires a newer extraction contract
    than this code's: a worker of this code must then leave it alone."""
    required = getattr(outbox, "required_body_contract", BODY_CONTRACT)
    return int(required) > _code_contract()


def _code_contract() -> int:
    # Read at call time, so the module's value is the one that counts.
    return int(globals()["BODY_CONTRACT"])
