"""Snippet windows and highlight positions on the display text."""

from __future__ import annotations

import random

import pytest

from collective.lancedb.snippet.window import DEFAULT_LENGTH
from collective.lancedb.snippet.window import ELLIPSIS
from collective.lancedb.snippet.window import FIELD_ORDER
from collective.lancedb.snippet.window import Snippet
from collective.lancedb.snippet.window import build_snippet
from collective.lancedb.snippet.window import highlight_terms
from collective.lancedb.text.normalize import normalize_for_match
from collective.lancedb.text.syntax import parse_catalog_text


def marked(snippet: Snippet) -> list[str]:
    return [snippet.text[start:end] for start, end in snippet.highlights]


def test_constants() -> None:
    assert DEFAULT_LENGTH == 160
    assert ELLIPSIS == "\u2026"
    assert FIELD_ORDER == ("body", "title", "description")


@pytest.mark.parametrize(
    ("body", "term"),
    [
        (
            "\u6771\u4eac\u90fd\u306e\u5929\u6c17\u306f\u6674\u308c\u3002\u6771\u4eac\u30bf\u30ef\u30fc",
            "\u6771\u4eac",
        ),
        ("cafe\u0301 and cafe\u0301", "caf\u00e9"),
        ("\U0001f600\U0001f600 emoji \U0001f600 then word", "word"),
        ("\uff21\uff22\uff23\u5546\u4e8b\u3068abc", "abc"),
        ("\uff76\uff9e\uff77\uff9e\uff78\uff9e \u30ac\u30ae", "\u30ac\u30ae"),
        ("Stra\u00dfe STRASSE", "strasse"),
    ],
)
def test_ranges_point_at_display_text(body: str, term: str) -> None:
    snippet = build_snippet({"body": body}, [term])
    assert snippet.matched
    assert snippet.highlights
    for piece in marked(snippet):
        assert normalize_for_match(piece) == term


def test_expanded_character_is_highlighted_whole() -> None:
    snippet = build_snippet({"body": "ab\u337fcd"}, ["\u682a\u5f0f"])
    assert snippet.highlights == ((2, 3),)
    assert marked(snippet) == ["\u337f"]


def test_collapsed_spaces() -> None:
    snippet = build_snippet({"body": "x  alpha \t\u3000 beta  y"}, ["alpha beta"])
    assert marked(snippet) == ["alpha \t\u3000 beta"]


def test_trailing_space_is_not_highlighted() -> None:
    snippet = build_snippet({"body": "x beta   "}, ["beta"])
    assert marked(snippet) == ["beta"]


def test_densest_window_and_ellipsis() -> None:
    body = "a" * 50 + " cat " + "b" * 100 + " cat dog cat " + "c" * 100
    snippet = build_snippet({"body": body}, ["cat", "dog"], length=40)
    # The window starts at the second "cat": three matches fit there.
    assert snippet.text.startswith(ELLIPSIS + "cat dog cat")
    assert snippet.text.endswith(ELLIPSIS)
    assert len(snippet.text) == 40 + 2
    assert marked(snippet) == ["cat", "dog", "cat"]
    assert snippet.highlights[0] == (1, 4)
    assert snippet.omitted_highlights == 1


def test_window_at_the_end_has_no_trailing_ellipsis() -> None:
    body = "x" * 100 + " cat"
    snippet = build_snippet({"body": body}, ["cat"], length=20)
    assert snippet.text == ELLIPSIS + body[-20:]
    assert marked(snippet) == ["cat"]


def test_equal_counts_take_the_earlier_window() -> None:
    body = "cat " + "x" * 50 + " cat " + "y" * 50
    snippet = build_snippet({"body": body}, ["cat"], length=10)
    assert not snippet.text.startswith(ELLIPSIS)
    assert snippet.highlights == ((0, 3),)


def test_short_field_is_returned_whole() -> None:
    snippet = build_snippet({"body": "a cat"}, ["cat"], length=5)
    assert snippet.text == "a cat"
    assert snippet.highlights == ((2, 5),)


def test_field_order() -> None:
    fields = {"body": "body cat", "title": "title cat", "description": "desc cat"}
    assert build_snippet(fields, ["cat"]).source == "body"
    fields["body"] = "nothing"
    assert build_snippet(fields, ["cat"]).source == "title"
    fields["title"] = "nothing"
    snippet = build_snippet(fields, ["cat"])
    assert snippet.source == "description"
    assert marked(snippet) == ["cat"]


def test_no_match_returns_head_and_matched_false() -> None:
    snippet = build_snippet({"body": "z" * 300, "title": "t"}, ["cat"], length=10)
    assert snippet == Snippet(
        text="z" * 10 + ELLIPSIS, source="body", highlights=(), matched=False
    )
    snippet = build_snippet({"body": "", "title": "title"}, ["cat"])
    assert (snippet.text, snippet.source, snippet.matched) == ("title", "title", False)
    snippet = build_snippet({}, ["cat"])
    assert (snippet.text, snippet.highlights, snippet.matched) == ("", (), False)


def test_no_terms_is_no_match() -> None:
    snippet = build_snippet({"body": "cat"}, [])
    assert not snippet.matched
    assert snippet.text == "cat"


def test_substring_inside_longer_word_is_highlighted() -> None:
    # Matching is by token, highlighting by substring: both are marked.
    snippet = build_snippet({"body": "the cat can concatenate"}, ["cat"])
    assert snippet.highlights == ((4, 7), (15, 18))


def test_overlapping_ranges_are_kept() -> None:
    snippet = build_snippet({"body": "aaa"}, ["aa"])
    assert snippet.highlights == ((0, 2), (1, 3))


def test_omitted_and_truncated_are_distinguished() -> None:
    body = "cat " * 5 + "x" * 100 + " cat"
    snippet = build_snippet({"body": body}, ["cat"], length=30, max_highlights=3)
    assert len(snippet.highlights) == 3
    assert snippet.truncated_highlights
    assert snippet.omitted_highlights == 1

    snippet = build_snippet({"body": body}, ["cat"], length=30, max_highlights=10)
    assert len(snippet.highlights) == 5
    assert not snippet.truncated_highlights
    assert snippet.omitted_highlights == 1


def test_match_across_the_window_edge_is_omitted_not_cut() -> None:
    body = "cat cat " + "x" * 3 + "cat"
    snippet = build_snippet({"body": body}, ["cat"], length=13)
    assert snippet.text.startswith("cat cat xxxca")
    assert snippet.highlights == ((0, 3), (4, 7))
    assert snippet.omitted_highlights == 1


def test_highlight_terms_skip_negated_leaves() -> None:
    node = parse_catalog_text('Alpha -beta "Gamma Delta" OR alpha').node
    assert node is not None
    assert highlight_terms(node) == ("alpha", "gamma delta")


PIECES = [
    "cat",
    "Cat",
    "\uff43\uff41\uff54",
    "\u337f",
    "\uff76\uff9e",
    "\U0001f600",
    "  ",
    "\t",
    "\u00e9",
    "e\u0301",
    "x",
    "\u682a\u5f0f",
    "\u30ac",
]


def test_ranges_are_within_text_and_ordered() -> None:
    rng = random.Random(7)
    for _ in range(1000):
        body = "".join(rng.choices(PIECES, k=rng.randint(0, 60)))
        terms = rng.sample(
            ["cat", "\u682a\u5f0f", "\u30ac", "\u00e9", "x x"], k=rng.randint(1, 3)
        )
        snippet = build_snippet(
            {"body": body}, terms, length=rng.randint(5, 40), max_highlights=4
        )
        assert list(snippet.highlights) == sorted(snippet.highlights)
        assert len(snippet.highlights) <= 4
        for start, end in snippet.highlights:
            assert 0 <= start < end <= len(snippet.text)
            piece = normalize_for_match(snippet.text[start:end])
            assert any(term in piece for term in terms), (body, terms)


def test_length_excludes_the_ellipsis() -> None:
    body = "x" * 50 + " cat " + "y" * 50
    snippet = build_snippet({"body": body}, ["cat"], length=20)
    assert snippet.text.startswith(ELLIPSIS)
    assert snippet.text.endswith(ELLIPSIS)
    assert len(snippet.text) == 20 + 2 * len(ELLIPSIS)
    head = build_snippet({"body": "z" * 30}, ["cat"], length=20)
    assert head.text == "z" * 20 + ELLIPSIS


def test_no_match_uses_first_non_empty_field() -> None:
    assert build_snippet(
        {"body": "", "title": "", "description": "d"}, ["x"]
    ).source == ("description")
    assert build_snippet({"body": "b", "title": "t"}, ["x"]).source == "body"
    assert build_snippet({"title": "t", "description": "d"}, ["x"]).source == "title"
    empty = build_snippet({"body": "", "title": ""}, ["x"])
    assert (empty.source, empty.text) == ("body", "")


def test_same_range_from_two_terms_is_one() -> None:
    snippet = build_snippet({"body": "a cat"}, ["cat", "cat", "cat"])
    assert snippet.highlights == ((2, 5),)
    # Two terms that normalize the same way mark the same range once.
    snippet = build_snippet({"body": "a CAT"}, ["cat", normalize_for_match("CAT")])
    assert snippet.highlights == ((2, 5),)
