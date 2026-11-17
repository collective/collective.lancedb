"""The invariants of the text query tree, checked where the nodes are made."""

from __future__ import annotations

import pytest

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import positive_leaves


@pytest.mark.parametrize("text", ["Foo", " foo", "foo ", "\uff21", "a  b"])
def test_leaf_must_be_normalized(text: str) -> None:
    with pytest.raises(ValueError):
        Term(text)
    with pytest.raises(ValueError):
        Phrase(text)


def test_normalized_leaves_are_accepted() -> None:
    assert Term("foo").text == "foo"
    assert Phrase("a b").text == "a b"


def test_empty_leaf_is_refused() -> None:
    with pytest.raises(ValueError):
        Term("")
    with pytest.raises(ValueError):
        Phrase("")


def test_all_and_any_of_are_not_empty() -> None:
    with pytest.raises(ValueError):
        All(())
    with pytest.raises(ValueError):
        AnyOf(())


def test_all_of_only_negations_is_refused() -> None:
    with pytest.raises(ValueError):
        All((Not(Term("a")),))
    with pytest.raises(ValueError):
        All((Not(Term("a")), Not(Phrase("b c"))))
    assert All((Term("a"), Not(Term("b")))).nodes[0] == Term("a")


def test_any_of_with_negation_is_refused() -> None:
    with pytest.raises(ValueError):
        AnyOf((Term("a"), Not(Term("b"))))


@pytest.mark.parametrize(
    "node",
    [Not(Term("a")), All((Term("a"),)), AnyOf((Term("a"),)), "a", None],
    ids=["not", "all", "any-of", "str", "none"],
)
def test_negation_holds_a_leaf_only(node: object) -> None:
    with pytest.raises(ValueError):
        Not(node)  # type: ignore[arg-type]


def test_children_must_be_nodes() -> None:
    with pytest.raises(ValueError):
        All(("a",))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AnyOf((Term("a"), "b"))  # type: ignore[arg-type]


def test_leaf_text_must_be_a_string() -> None:
    with pytest.raises(ValueError):
        Term(None)  # type: ignore[arg-type]


def test_positive_leaves_skip_negated_leaves() -> None:
    node = All((Term("a"), Not(Term("b")), Phrase("c d"), Not(Phrase("f g"))))
    assert positive_leaves(node) == [Term("a"), Phrase("c d")]
    assert positive_leaves(Term("x")) == [Term("x")]


def test_positive_leaves_are_distinct_in_first_seen_order() -> None:
    node = AnyOf(
        (
            All((Term("c"), Not(Term("b")), Term("a"))),
            Term("e"),
            All((Term("a"), Not(Phrase("f g")))),
            Term("c"),
        )
    )
    assert positive_leaves(node) == [Term("c"), Term("a"), Term("e")]
