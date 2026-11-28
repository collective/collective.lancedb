"""The parser of the catalog query syntax (the ZCTextIndex syntax).

The index and the search service both read the text of a query with
``parse_catalog_text``. It never raises: Plone drops a ``SearchableText``
that raises a parse error and lists everything instead, so a query that
cannot be answered says why in the result.

Tokens, operators, ``*``, ``?`` and a leading ``-`` are recognised on the
ASCII characters of the raw input only; the content of an atom is
normalized afterwards. Normalizing first would turn a full-width question
mark into ``?`` and refuse an ordinary question.

Only expressions whose candidates can be limited are accepted: a negation
holds a leaf, stands directly in an AND and needs a positive sibling, and
an OR holds no negation.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.normalize import normalize_for_match

PARSE_ERROR = "parse_error"
UNSUPPORTED_SYNTAX = "unsupported_syntax"
_REASONS = (PARSE_ERROR, UNSUPPORTED_SYNTAX)

# An unclosed quote stays a lone '"' token, which is a parse error.
_TOKEN = re.compile(r'-"[^"]*"\*?|"[^"]*"\*?|[()]|[^\s"()]+|"')
_OPERATORS = {"AND", "OR", "NOT"}
# Deeper nesting is refused rather than risking the recursion limit.
_MAX_DEPTH = 100


@dataclass(frozen=True)
class ParsedText:
    """Exactly one of: a query to answer, the reason not to answer, or an
    input without words (nothing is returned and nothing is reported)."""

    node: TextQuery | None = None
    reason: str | None = None
    empty: bool = False

    def __post_init__(self) -> None:
        flags = [self.node is not None, self.reason is not None, self.empty]
        if flags.count(True) != 1:
            raise ValueError("exactly one of node, reason and empty is set")
        if self.reason is not None and self.reason not in _REASONS:
            raise ValueError(f"unknown reason {self.reason!r}")


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- Raw tree: what was written, before the rules on negation are applied.


@dataclass(frozen=True)
class _Leaf:
    node: Term | Phrase


@dataclass(frozen=True)
class _Wordless:
    """An atom without a letter, digit or mark (``&``, a lone ``-``)."""


@dataclass(frozen=True)
class _Unsupported:
    """An atom that cannot be searched without widening the search."""


@dataclass(frozen=True)
class _Negated:
    child: _Raw


@dataclass(frozen=True)
class _And:
    children: tuple[_Raw, ...]


@dataclass(frozen=True)
class _Or:
    children: tuple[_Raw, ...]


@dataclass(frozen=True)
class _Group:
    inner: _Raw


_Raw = _Leaf | _Wordless | _Unsupported | _Negated | _And | _Or | _Group


def parse_catalog_text(text: str) -> ParsedText:
    try:
        tokens = _TOKEN.findall(text or "")
        if not tokens:
            return ParsedText(empty=True)
        node = _convert_top(_Parser(tokens).parse())
    except _Refused as refused:
        return ParsedText(reason=refused.reason)
    if node is None:
        return ParsedText(empty=True)
    return ParsedText(node=node)


def _is_operator(token: str | None, name: str | None = None) -> bool:
    if token is None or not token.isascii():
        return False
    upper = token.upper()
    return upper == name if name else upper in _OPERATORS


class _Parser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.position = 0
        self.depth = 0

    def peek(self) -> str | None:
        if self.position < len(self.tokens):
            return self.tokens[self.position]
        return None

    def take(self) -> str:
        token = self.tokens[self.position]
        self.position += 1
        return token

    def parse(self) -> _Raw:
        node = self.parse_or()
        if self.peek() is not None:
            raise _Refused(PARSE_ERROR)
        return node

    def parse_or(self) -> _Raw:
        children = [self.parse_and()]
        while _is_operator(self.peek(), "OR"):
            self.take()
            children.append(self.parse_and())
        return children[0] if len(children) == 1 else _Or(tuple(children))

    def parse_and(self) -> _Raw:
        children = [self.parse_not()]
        while True:
            token = self.peek()
            if token is None or token == ")" or _is_operator(token, "OR"):
                break
            if _is_operator(token, "AND"):
                self.take()
            children.append(self.parse_not())
        return _And(tuple(children))

    def parse_not(self) -> _Raw:
        token = self.peek()
        if _is_operator(token, "NOT"):
            self.take()
            # NOT NOT a and NOT -a are read so that they can be refused as
            # double negations rather than as malformed input.
            if _is_operator(self.peek(), "NOT"):
                raise _Refused(UNSUPPORTED_SYNTAX)
            return _Negated(self.parse_not())
        if token is not None and token.startswith("--"):
            # A double negation, also when the lexer splits it from a quoted
            # phrase ('--"b"' is read as "--" and '"b"').
            self.take()
            return _Unsupported()
        if token is not None and token.startswith('-"'):
            return _Negated(_quoted_atom(self.take()[1:]))
        if token is not None and token.startswith("-") and len(token) > 1:
            return _Negated(_word_atom(self.take()[1:]))
        return self.parse_primary()

    def parse_primary(self) -> _Raw:
        token = self.peek()
        if token is None or token in {")", '"'} or _is_operator(token):
            raise _Refused(PARSE_ERROR)
        self.take()
        if token == "(":
            self.depth += 1
            if self.depth > _MAX_DEPTH:
                raise _Refused(PARSE_ERROR)
            inner = self.parse_or()
            if self.peek() != ")":
                raise _Refused(PARSE_ERROR)
            self.take()
            self.depth -= 1
            return _Group(inner)
        if token.startswith('"'):
            return _quoted_atom(token)
        return _word_atom(token)


def _word_atom(word: str) -> _Raw:
    if word.startswith("-") and len(word) > 1:
        # A second leading "-" is a double negation.
        return _Unsupported()
    if "?" in word:
        return _Unsupported()
    stripped = word.removeprefix("*").removesuffix("*")
    if not stripped or "*" in stripped:
        return _Unsupported()
    return _classify(normalize_for_match(stripped), quoted=False)


def _quoted_atom(token: str) -> _Raw:
    content = token.removesuffix("*")[1:-1]
    return _classify(normalize_for_match(content), quoted=True)


def _is_word_character(char: str) -> bool:
    return unicodedata.category(char)[0] in "LNM"


def _classify(text: str, *, quoted: bool) -> _Raw:
    if not any(_is_word_character(char) for char in text):
        return _Wordless()
    if quoted or not all(_is_word_character(char) for char in text):
        return _Leaf(Phrase(text))
    return _Leaf(Term(text))


# --- Conversion: apply the rules on negation and drop wordless atoms.


def _unwrap(node: _Raw) -> _Raw:
    while True:
        if isinstance(node, _Group):
            node = node.inner
        elif isinstance(node, _And | _Or) and len(node.children) == 1:
            node = node.children[0]
        else:
            return node


def _convert_top(node: _Raw) -> TextQuery | None:
    node = _unwrap(node)
    if isinstance(node, _Negated):
        negated = _negate(node.child)
        if negated is None:
            return None
        raise _Refused(PARSE_ERROR)
    return _convert(node, top=True)


def _negate(child: _Raw) -> Not | None:
    child = _unwrap(child)
    if isinstance(child, _Leaf):
        return Not(child.node)
    if isinstance(child, _Wordless):
        # Excluding nothing leaves the positive part unchanged.
        return None
    # A double negation, a negated expression or an unsupported atom.
    raise _Refused(UNSUPPORTED_SYNTAX)


def _convert(node: _Raw, *, top: bool) -> TextQuery | None:
    if isinstance(node, _Leaf):
        return node.node
    if isinstance(node, _Wordless):
        return None
    if isinstance(node, _Group):
        return _convert(node.inner, top=False)
    if isinstance(node, _And):
        return _convert_and(node, top=top)
    if isinstance(node, _Or):
        return _convert_or(node)
    # An unsupported atom, or a negation outside an AND.
    raise _Refused(UNSUPPORTED_SYNTAX)


def _convert_and(node: _And, *, top: bool) -> TextQuery | None:
    items: list[TextQuery] = []
    for child in node.children:
        converted: TextQuery | None
        if isinstance(child, _Negated):
            converted = _negate(child.child)
        else:
            converted = _convert(child, top=False)
        if isinstance(converted, All):
            items.extend(converted.nodes)
        elif converted is not None:
            items.append(converted)
    if not items:
        return None
    if all(isinstance(item, Not) for item in items):
        # No positive word: nothing to limit the candidates with.
        raise _Refused(PARSE_ERROR if top else UNSUPPORTED_SYNTAX)
    return items[0] if len(items) == 1 else All(tuple(items))


def _convert_or(node: _Or) -> TextQuery | None:
    items: list[TextQuery] = []
    for child in node.children:
        # A negated child is a nested AND without a positive word, which
        # _convert_and refuses.
        converted = _convert(child, top=False)
        if isinstance(converted, AnyOf):
            items.extend(converted.nodes)
        elif converted is not None:
            items.append(converted)
    if not items:
        return None
    return items[0] if len(items) == 1 else AnyOf(tuple(items))
