"""The parser of the catalog query syntax: one parser, never raising."""

from __future__ import annotations

import random
import unicodedata

import pytest

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.syntax import PARSE_ERROR
from collective.lancedb.text.syntax import UNSUPPORTED_SYNTAX
from collective.lancedb.text.syntax import ParsedText
from collective.lancedb.text.syntax import parse_catalog_text

a, b, c, d = Term("a"), Term("b"), Term("c"), Term("d")

ACCEPTED: list[tuple[str, TextQuery]] = [
    ("a", a),
    ("a b", All((a, b))),
    ("a AND b", All((a, b))),
    ("a OR b", AnyOf((a, b))),
    ('"a b"', Phrase("a b")),
    ("a AND NOT b", All((a, Not(b)))),
    ("a -b", All((a, Not(b)))),
    ("a NOT b", All((a, Not(b)))),
    ('a AND NOT "b c"', All((a, Not(Phrase("b c"))))),
    ('a -"b c"', All((a, Not(Phrase("b c"))))),
    ("a AND NOT b AND NOT c", All((a, Not(b), Not(c)))),
    ("(a AND NOT b) OR c", AnyOf((All((a, Not(b))), c))),
    ("a AND (b OR c) AND NOT d", All((a, AnyOf((b, c)), Not(d)))),
    ('foo"("bar")"*', All((Term("foo"), Term("bar")))),
    ("\u6599\u91d1\u306f\uff1f", Phrase("\u6599\u91d1\u306f?")),
    ("\uff23\uff0b\uff0b", Phrase("c++")),
    ("\uff08\u6771\u4eac\uff09", Phrase("(\u6771\u4eac)")),
    ("a \uff21\uff2e\uff24 b", All((a, Term("and"), b))),
    ("a \uff0db", All((a, Phrase("-b")))),
    ('"what?"', Phrase("what?")),
    ('"a*b"', Phrase("a*b")),
    ("a -&", a),
    ('a -"("', a),
    ("a\u00a8b", Phrase("a \u0308b")),
]

REFUSED: list[tuple[str, str]] = [
    ("a AND (b OR NOT c)", UNSUPPORTED_SYNTAX),
    ("a OR NOT b", UNSUPPORTED_SYNTAX),
    ("a AND (NOT b AND NOT c)", UNSUPPORTED_SYNTAX),
    ("a AND (NOT b)", UNSUPPORTED_SYNTAX),
    ("a AND NOT (b OR c)", UNSUPPORTED_SYNTAX),
    ("NOT NOT a", UNSUPPORTED_SYNTAX),
    ("a AND NOT NOT b", UNSUPPORTED_SYNTAX),
    ("a NOT -b", UNSUPPORTED_SYNTAX),
    ("NOT a", PARSE_ERROR),
    ("-a", PARSE_ERROR),
    ("-a -b", PARSE_ERROR),
    ("(NOT a)", PARSE_ERROR),
    ("((-a))", PARSE_ERROR),
    ("--a", UNSUPPORTED_SYNTAX),
    ("a --b", UNSUPPORTED_SYNTAX),
    ("foo**", UNSUPPORTED_SYNTAX),
    ("**foo", UNSUPPORTED_SYNTAX),
    ("**", UNSUPPORTED_SYNTAX),
    ("(" * 101 + "a" + ")" * 101, PARSE_ERROR),
    ("a AND", PARSE_ERROR),
    ("(a", PARSE_ERROR),
    ("a)", PARSE_ERROR),
    ('"a', PARSE_ERROR),
    ("AND", PARSE_ERROR),
    ("a * b", UNSUPPORTED_SYNTAX),
    ("a ? b", UNSUPPORTED_SYNTAX),
    ("a fo*o", UNSUPPORTED_SYNTAX),
]

EMPTY = ["", "   ", "&", "-", "\uff1f", "\uff0a", "\u3000"]


@pytest.mark.parametrize(("text", "node"), ACCEPTED, ids=[t for t, _ in ACCEPTED])
def test_accepted_expressions(text: str, node: TextQuery) -> None:
    assert parse_catalog_text(text) == ParsedText(node=node)


@pytest.mark.parametrize(("text", "reason"), REFUSED, ids=[t[:20] for t, _ in REFUSED])
def test_refused_expressions(text: str, reason: str) -> None:
    assert parse_catalog_text(text) == ParsedText(reason=reason)


@pytest.mark.parametrize("text", EMPTY)
def test_empty_input(text: str) -> None:
    assert parse_catalog_text(text) == ParsedText(empty=True)


ATOMS: list[tuple[str, TextQuery | str | None]] = [
    # operator words in the place of an atom
    ("OR", PARSE_ERROR),
    ("a OR", PARSE_ERROR),
    # quoted: normalized; a phrase as soon as it holds a letter or digit
    ('"Foo"', Phrase("foo")),
    ('"Foo  Bar"', Phrase("foo bar")),
    ('""', None),
    ('"&"', None),
    # star at either end is dropped, no prefix search
    ("foo*", Term("foo")),
    ("*foo", Term("foo")),
    ("*", UNSUPPORTED_SYNTAX),
    ("fo*o", UNSUPPORTED_SYNTAX),
    ("foo?", UNSUPPORTED_SYNTAX),
    # no letter, digit or mark: dropped next to a positive atom
    ("a & b", All((a, b))),
    ("& a", a),
    ("a -&", a),
    ("a OR &", a),
    # letters and symbols mixed: a phrase
    ("foo-bar", Phrase("foo-bar")),
    ("a.b", Phrase("a.b")),
    ("C++", Phrase("c++")),
    # otherwise a term, normalized
    ("Foo", Term("foo")),
    ("\uff76\uff9e\uff77\uff9e", Term("\u30ac\u30ae")),
]


@pytest.mark.parametrize(("text", "expected"), ATOMS, ids=[t for t, _ in ATOMS])
def test_atoms(text: str, expected: TextQuery | str | None) -> None:
    result = parse_catalog_text(text)
    if expected is None:
        assert result == ParsedText(empty=True)
    elif isinstance(expected, str):
        assert result == ParsedText(reason=expected)
    else:
        assert result == ParsedText(node=expected)


@pytest.mark.parametrize("word", ["and", "And", "aNd"])
def test_operators_are_case_insensitive(word: str) -> None:
    assert parse_catalog_text(f"a {word} b").node == All((a, b))
    assert parse_catalog_text("a or b").node == AnyOf((a, b))
    assert parse_catalog_text("a not b").node == All((a, Not(b)))


def test_quoted_operator_is_a_word() -> None:
    assert parse_catalog_text('a "and" b').node == All((a, Phrase("and"), b))


def test_implicit_and() -> None:
    assert parse_catalog_text("a b c").node == All((a, b, c))
    assert parse_catalog_text("a (b c)").node == All((a, b, c))


def test_precedence_or_below_and() -> None:
    assert parse_catalog_text("a b OR c").node == AnyOf((All((a, b)), c))
    assert parse_catalog_text("a OR b c").node == AnyOf((a, All((b, c))))
    assert parse_catalog_text("a OR b AND c OR d").node == AnyOf((a, All((b, c)), d))


def test_trailing_star_after_closing_quote_is_dropped() -> None:
    assert parse_catalog_text('"a b"*').node == Phrase("a b")
    assert parse_catalog_text('x -"a b"*').node == All((Term("x"), Not(Phrase("a b"))))
    # What the search form sends for foo(bar) after munge_search_term.
    assert parse_catalog_text('foo"("bar")"*').node == All((Term("foo"), Term("bar")))


@pytest.mark.parametrize(
    ("text", "node"),
    [
        ("\u6599\u91d1\u306f\uff1f", Phrase("\u6599\u91d1\u306f?")),
        ("\uff23\uff0b\uff0b", Phrase("c++")),
        ("\uff08\u6771\u4eac\uff09", Phrase("(\u6771\u4eac)")),
        ("a \uff21\uff2e\uff24 b", All((a, Term("and"), b))),
        ("a \uff2f\uff32 b", All((a, Term("or"), b))),
        ("\uff2e\uff2f\uff34 a", All((Term("not"), a))),
        ("a \uff0db", All((a, Phrase("-b")))),
        ("\uff02a b\uff02", All((Phrase('"a'), Phrase('b"')))),
    ],
)
def test_fullwidth_symbols_are_not_syntax(text: str, node: TextQuery) -> None:
    assert parse_catalog_text(text).node == node


def test_not_without_and_and_leading_star_differ_from_zctextindex() -> None:
    assert parse_catalog_text("a NOT b").node == All((a, Not(b)))
    assert parse_catalog_text("*foo").node == Term("foo")

    query_parser = pytest.importorskip("Products.ZCTextIndex.QueryParser")
    lexicon = pytest.importorskip("Products.ZCTextIndex.Lexicon")
    parse_tree = pytest.importorskip("Products.ZCTextIndex.ParseTree")
    zc = query_parser.QueryParser(lexicon.Lexicon(lexicon.Splitter()))
    with pytest.raises(parse_tree.ParseError):
        zc.parseQuery("a NOT b")


def test_deep_nesting_does_not_raise() -> None:
    assert parse_catalog_text("(" * 5000 + "a" + ")" * 5000).reason == PARSE_ERROR
    assert parse_catalog_text("x " + "NOT " * 5000 + "a").reason is not None
    assert parse_catalog_text("x " + "-" * 5000 + "a").reason == UNSUPPORTED_SYNTAX


ALPHABET = [
    *"abcxyz019",
    *' \t"()*?-&.+',
    "AND",
    "OR",
    "NOT",
    "and",
    "\u3000",
    "\u0301",
    "\uff1f",
    "\uff0a",
    "\uff08",
    "\uff09",
    "\uff0d",
    "\uff02",
    "\u00a8",
    "\u337f",
    "\uff76\uff9e",
    "\u304b",
    "\ud7a3",
    "\u0130",
]


def test_never_raises() -> None:
    rng = random.Random(4)
    for _ in range(1000):
        pieces = rng.choices(ALPHABET, k=rng.randint(0, 20))
        text = "".join(
            piece if rng.random() < 0.6 else f" {piece} " for piece in pieces
        )
        result = parse_catalog_text(text)
        assert isinstance(result, ParsedText), text


def test_result_has_exactly_one_of_node_reason_empty() -> None:
    with pytest.raises(ValueError):
        ParsedText()
    with pytest.raises(ValueError):
        ParsedText(node=a, reason=PARSE_ERROR)
    with pytest.raises(ValueError):
        ParsedText(node=a, empty=True)
    with pytest.raises(ValueError):
        ParsedText(reason="other")
    for text, _ in [*ACCEPTED, *REFUSED, *((t, "") for t in EMPTY)]:
        result = parse_catalog_text(text)
        flags = [result.node is not None, result.reason is not None, result.empty]
        assert flags.count(True) == 1, text


# Characters whose NFKC form holds a space.
SPACE_EXPANDING = [
    char
    for char in map(chr, range(0x80, 0x3400))
    if " " in unicodedata.normalize("NFKC", char)
    and any(
        unicodedata.category(c)[0] in "LNM" for c in unicodedata.normalize("NFKC", char)
    )
]


def test_term_never_contains_whitespace() -> None:
    assert SPACE_EXPANDING, "the list of space-expanding characters is empty"
    for char in ["\u00a8", "\u00b4", "\u02d8", *SPACE_EXPANDING]:
        node = parse_catalog_text(f"a{char}b").node
        leaves = node.nodes if isinstance(node, All) else (node,)
        for leaf in leaves:
            assert not (isinstance(leaf, Term) and " " in leaf.text), hex(ord(char))
    assert parse_catalog_text("a\u00a8b").node == Phrase("a \u0308b")


def test_star_and_question_inside_quotes_are_characters() -> None:
    assert parse_catalog_text('"what?"').node == Phrase("what?")
    assert parse_catalog_text('"a*b"').node == Phrase("a*b")
    assert parse_catalog_text('"a*b"*').node == Phrase("a*b")
    assert parse_catalog_text('"*"').empty


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("foo*", Term("foo")),
        ("*foo*", Term("foo")),
        ("foo**", None),
        ("**foo", None),
        ("**", None),
        ("*", None),
    ],
)
def test_only_one_star_is_stripped_per_edge(text: str, expected: Term | None) -> None:
    result = parse_catalog_text(text)
    if expected is None:
        assert result.reason == UNSUPPORTED_SYNTAX
    else:
        assert result.node == expected


def test_double_dash_is_double_negation() -> None:
    assert parse_catalog_text("--a").reason == UNSUPPORTED_SYNTAX
    assert parse_catalog_text("a --b").reason == UNSUPPORTED_SYNTAX
    # The lexer reads '--"b"' as "--" and '"b"': the negation is not dropped.
    assert parse_catalog_text('a --"b"').reason == UNSUPPORTED_SYNTAX
    assert parse_catalog_text("a --").reason == UNSUPPORTED_SYNTAX
    # A dash inside a word is a symbol of the word.
    assert parse_catalog_text("a-b").node == Phrase("a-b")


def test_negation_of_tokenless_atom_is_dropped() -> None:
    assert parse_catalog_text("a -&").node == a
    assert parse_catalog_text('a -"("').node == a
    assert parse_catalog_text("a AND NOT &").node == a
    assert parse_catalog_text("-&").empty


def test_nesting_limit() -> None:
    assert parse_catalog_text("(" * 100 + "a" + ")" * 100).node == a
    assert parse_catalog_text("(" * 101 + "a" + ")" * 101).reason == PARSE_ERROR


def test_negation_only_whole_vs_nested() -> None:
    for whole in ["NOT a", "-a", "-a -b", "(NOT a)", "((-a))", "(-a -b)"]:
        assert parse_catalog_text(whole).reason == PARSE_ERROR, whole
    for nested in ["a AND (NOT b)", "a AND (NOT b AND NOT c)", "a (-b)", "a OR (-b)"]:
        assert parse_catalog_text(nested).reason == UNSUPPORTED_SYNTAX, nested
