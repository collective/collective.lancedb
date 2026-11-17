"""Normalization for matching: idempotent, and the same with or without
origins, chunk by chunk or on the whole string."""

from __future__ import annotations

import sys
import unicodedata

import pytest

from collective.lancedb.text.normalize import NORMALIZE_VERSION
from collective.lancedb.text.normalize import normalize_for_match
from collective.lancedb.text.normalize import normalize_with_origins
from collective.lancedb.text.normalize import unicode_version


def whole_string_rule(text: str) -> str:
    """The rule applied to the whole string at once (the reference)."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = unicodedata.normalize("NFKC", text)
    return " ".join(text.split())


def every_code_point() -> list[str]:
    return [
        chr(code) for code in range(sys.maxunicode + 1) if not 0xD800 <= code <= 0xDFFF
    ]


# Pairs that join or change when normalized together.
PAIRS = [
    "e\u0301",  # base + combining accent
    "\u304b\u3099",  # hiragana + combining voiced mark
    "\uff76\uff9e",  # half-width katakana + half-width voiced mark
    "\uff8a\uff9f",  # half-width katakana + half-width semi-voiced mark
    "\u1100\u1161",  # leading + vowel jamo
    "\u1100\u1161\u11a8",  # leading + vowel + trailing jamo
    "\uac00\u11a8",  # LV syllable + trailing jamo
    "\uffa1\uffc2",  # half-width compatibility jamo
    "\u0130",  # capital I with dot above
    "\u0130\u0301",
    "\u00df",
    "\u1e9e",
    "\u0345\u0301",
    "\u0b47\u0b3e",  # second of a composition with combining class 0
    "\u09c7\u09be",
    "\u0dd9\u0dcf",
    "\u00a8a",
    "a\u00a8",
    "\u3000\u0301",
    "\u337f",
]


def test_normalize_is_idempotent_for_every_code_point() -> None:
    problems = [
        hex(ord(char))
        for char in every_code_point()
        if normalize_for_match(normalize_for_match(char)) != normalize_for_match(char)
    ]
    assert not problems


@pytest.mark.parametrize("text", PAIRS)
def test_normalize_is_idempotent_for_pairs(text: str) -> None:
    once = normalize_for_match(text)
    assert normalize_for_match(once) == once


def _interesting() -> list[str]:
    return [
        char
        for char in every_code_point()
        if unicodedata.combining(unicodedata.normalize("NFKC", char)[0])
        or 0x1160 <= ord(unicodedata.normalize("NFKC", char)[0]) <= 0x11FF
    ]


def test_chunked_result_equals_whole_string_result() -> None:
    problems = []
    for char in every_code_point():
        for text in ("a" + char, char + "\u0301", char + "\uff9e"):
            if normalize_for_match(text) != whole_string_rule(text):
                problems.append(text)
    bases = ["a", "\u304b", "\uff76", "\u1100", "\uac00", "\u0b47", "\u0130", " "]
    for char in _interesting():
        for base in bases:
            text = base + char + char
            if normalize_for_match(text) != whole_string_rule(text):
                problems.append(text)
    for text in PAIRS:
        if normalize_for_match(text) != whole_string_rule(text):
            problems.append(text)
    assert not problems, [hex(ord(c)) for text in problems[:5] for c in text]


@pytest.mark.parametrize(
    "text",
    [*PAIRS, "  Hello\t\u3000World  ", "\u337f\u304b\u3099 x", "", " ", "ab  cd"],
)
def test_origins_invariants(text: str) -> None:
    result = normalize_with_origins(text)
    assert result.text == whole_string_rule(text)
    assert len(result.origins) == len(result.text)
    assert list(result.origins) == sorted(result.origins)
    assert all(0 <= origin < len(text) for origin in result.origins)


def test_origins_of_expanded_and_composed_characters() -> None:
    expanded = normalize_with_origins("x\u337fy")
    assert expanded.text == "x\u682a\u5f0f\u4f1a\u793ey"
    assert expanded.origins == (0, 1, 1, 1, 1, 2)

    composed = normalize_with_origins("a\u304b\u3099b")
    assert composed.text == "a\u304cb"
    assert composed.origins == (0, 1, 3)

    spaces = normalize_with_origins(" a \t\u3000 b ")
    assert spaces.text == "a b"
    assert spaces.origins == (1, 2, 6)


def test_casefold_not_lower() -> None:
    assert normalize_for_match("Stra\u00dfe") == normalize_for_match("STRASSE")


@pytest.mark.parametrize("text", [None, "", " ", "\t\u3000\n"])
def test_none_and_empty(text: str | None) -> None:
    assert normalize_for_match(text) == ""
    assert normalize_with_origins(text).text == ""
    assert normalize_with_origins(text).origins == ()


def test_versions_are_published() -> None:
    assert NORMALIZE_VERSION == "normalize-1"
    assert unicode_version() == unicodedata.unidata_version
