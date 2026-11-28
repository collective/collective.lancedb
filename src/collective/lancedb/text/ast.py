"""The tree of a text query.

The nodes check their invariants when they are made, so that every
consumer (the enumeration, the highlighting) can rely on them: leaves are
non-empty and already normalized, a negation holds a leaf only, an AND has
at least one positive child and an OR has no negated child.
"""

from __future__ import annotations

from dataclasses import dataclass

from collective.lancedb.text.normalize import normalize_for_match


def _check_leaf_text(text: object) -> None:
    if not isinstance(text, str) or not text:
        raise ValueError("a leaf needs a non-empty string")
    if normalize_for_match(text) != text:
        raise ValueError("the text of a leaf must be normalized for matching")


@dataclass(frozen=True)
class Term:
    """One word."""

    text: str

    def __post_init__(self) -> None:
        _check_leaf_text(self.text)


@dataclass(frozen=True)
class Phrase:
    """Words that must be adjacent."""

    text: str

    def __post_init__(self) -> None:
        _check_leaf_text(self.text)


@dataclass(frozen=True)
class Not:
    """The negation of a leaf; negating a whole expression is not expressible."""

    node: Term | Phrase

    def __post_init__(self) -> None:
        if not isinstance(self.node, Term | Phrase):
            raise ValueError("only a leaf can be negated")


@dataclass(frozen=True)
class All:
    """AND of the children."""

    nodes: tuple[TextQuery, ...]

    def __post_init__(self) -> None:
        _check_children(self.nodes)
        if all(isinstance(node, Not) for node in self.nodes):
            raise ValueError("an AND needs at least one positive child")


@dataclass(frozen=True)
class AnyOf:
    """OR of the children."""

    nodes: tuple[TextQuery, ...]

    def __post_init__(self) -> None:
        _check_children(self.nodes)
        if any(isinstance(node, Not) for node in self.nodes):
            raise ValueError("an OR cannot hold a negation")


TextQuery = Term | Phrase | Not | All | AnyOf
Leaf = Term | Phrase


def _check_children(nodes: object) -> None:
    if not isinstance(nodes, tuple) or not nodes:
        raise ValueError("an AND or an OR needs a non-empty tuple of nodes")
    if not all(isinstance(node, TextQuery) for node in nodes):
        raise ValueError("the children must be query nodes")


def positive_leaves(node: TextQuery) -> list[Leaf]:
    """The leaves that are not negated, each once, in order of appearance."""
    found: dict[Leaf, None] = {}
    _collect(node, found)
    return list(found)


def _collect(node: TextQuery, found: dict[Leaf, None]) -> None:
    if isinstance(node, Term | Phrase):
        found.setdefault(node, None)
    elif isinstance(node, All | AnyOf):
        for child in node.nodes:
            _collect(child, found)
