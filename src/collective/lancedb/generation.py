"""Generations: the order of writes for one document.

A generation is the id of the ZODB transaction that recorded the work, as a
zero-padded 16-digit lowercase hex string. Because every generation has the
same length, comparing the strings compares the numbers; both Python and the
LanceDB filters compare them as strings, never as numbers.

This module imports neither Plone nor ZODB.
"""

from __future__ import annotations

#: Length of a ZODB transaction id in bytes.
TID_BYTES = 8

#: Length of a generation string.
GENERATION_LENGTH = TID_BYTES * 2

_HEX_DIGITS = frozenset("0123456789abcdef")


def tid_to_generation(tid: bytes) -> str:
    """Turn an 8-byte transaction id into a generation string."""
    if not isinstance(tid, bytes | bytearray):
        raise TypeError(f"a transaction id is bytes, not {type(tid).__name__}")
    if len(tid) != TID_BYTES:
        raise ValueError(f"a transaction id has {TID_BYTES} bytes, not {len(tid)}")
    return bytes(tid).hex()


def validate_generation(value: str) -> None:
    """Raise ``ValueError`` unless ``value`` is a well-formed generation.

    Upper case or a different length would compare in the wrong order, so
    such values are rejected instead of being compared.
    """
    if not isinstance(value, str):
        raise TypeError(f"a generation is a str, not {type(value).__name__}")
    if len(value) != GENERATION_LENGTH or not _HEX_DIGITS.issuperset(value):
        raise ValueError(f"a generation has {GENERATION_LENGTH} lowercase hex digits")
