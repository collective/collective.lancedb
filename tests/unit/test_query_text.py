from __future__ import annotations

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.vector.service import has_negation
from collective.lancedb.vector.service import vector_text


def test_plain_query_text() -> None:
    assert vector_text(Term("plone")) == "plone"
    assert vector_text(All((Term("search"), Term("permissions")))) == (
        "search permissions"
    )


def test_phrase_and_or_are_embedded_without_operators() -> None:
    node = All(
        (
            Phrase("full text"),
            AnyOf((Term("index"), All((Term("catalog"), Phrase("two words"))))),
        )
    )
    # The words, in the order written; no AND, OR, quotes or brackets.
    assert vector_text(node) == "full text index catalog two words"
    # A leaf written twice is embedded once.
    assert vector_text(AnyOf((Term("a"), All((Term("b"), Term("a")))))) == "a b"


def test_negation_is_found_anywhere_in_the_query() -> None:
    assert not has_negation(Term("a"))
    assert not has_negation(Phrase("a b"))
    assert not has_negation(All((Term("a"), AnyOf((Term("b"), Phrase("c d"))))))
    assert has_negation(All((Term("a"), Not(Term("b")))))
    assert has_negation(
        All((Term("a"), AnyOf((Term("b"), All((Term("c"), Not(Phrase("d e"))))))))
    )
    assert has_negation(Not(Term("a")))


def test_negated_words_are_not_embedded() -> None:
    # The service refuses such a query; should one get here, the excluded
    # word must not pull results towards it.
    assert vector_text(All((Term("a"), Not(Term("b"))))) == "a"
