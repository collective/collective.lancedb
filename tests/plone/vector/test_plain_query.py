"""mode=vector takes the search text as a sentence, not as a query.

The syntax of the full-text search gives a meaning to ``?``, ``*``,
quotes, brackets and the words AND, OR and NOT. A question asked of the
vector search is none of that: it is embedded as it was typed. Keyword
and hybrid searches keep the syntax; they are shown here only to make
sure of that.
"""

from __future__ import annotations

import pytest
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from .test_worker_to_rest import Flow
from .test_worker_to_rest import flow  # noqa: F401
from .test_worker_to_rest import until_ready

pytestmark = [pytest.mark.plone, pytest.mark.lancedb]

#: Texts the full-text syntax refuses or reads as operators.
SENTENCES = [
    "opening hours?",
    "is the harbor not open on sunday",
    "harbor NOT ferry",
    "not",
    "harbor and ferry or",
    "(harbor",
    '"opening hours',
    "harbor*",
    "what about -ferry?",
]


@pytest.mark.parametrize("text", SENTENCES)
def test_vector_search_answers_a_sentence_as_it_is(flow: Flow, text: str) -> None:  # noqa: F811
    until_ready(flow)
    flow.model.calls.clear()
    code, found = flow.rest(text, "vector")
    assert code == 200, found
    assert found["items"]
    # The model got the text as it was typed: nothing was taken out of it
    # and nothing was read as an operator.
    assert flow.model.calls == [("query", (text,))]


def test_vector_search_text_is_trimmed_only(flow: Flow) -> None:  # noqa: F811
    until_ready(flow)
    flow.model.calls.clear()
    code, _ = flow.rest("  opening   hours?  ", "vector")
    assert code == 200
    assert flow.model.calls == [("query", ("opening   hours?",))]


def answers(flow: Flow, text: str, mode: str) -> tuple[int, str | None]:  # noqa: F811
    code, found = flow.rest(text, mode)
    return code, found.get("error", {}).get("reason")


#: What keyword and hybrid searches answer to the same texts, by the rules
#: of the full-text syntax: (text, keyword, hybrid). Unchanged by how
#: mode=vector reads them.
SYNTAX = [
    ("opening hours?", (400, "unsupported_syntax"), (400, "unsupported_syntax")),
    ("harbor NOT ferry", (200, None), (400, "unsupported_syntax")),
    ("is the harbor not open", (200, None), (400, "unsupported_syntax")),
    ("(harbor", (400, "parse_error"), (400, "parse_error")),
    ("not", (400, "parse_error"), (400, "parse_error")),
]


@pytest.mark.parametrize(("text", "keyword", "hybrid"), SYNTAX)
def test_other_modes_keep_the_syntax(
    flow: Flow,  # noqa: F811
    text: str,
    keyword: tuple[int, str | None],
    hybrid: tuple[int, str | None],
) -> None:
    until_ready(flow)
    assert answers(flow, text, "keyword") == keyword
    assert answers(flow, text, "hybrid") == hybrid
    assert answers(flow, text, "vector") == (200, None)


def test_keyword_search_still_excludes_by_not(flow: Flow) -> None:  # noqa: F811
    until_ready(flow)
    code, found = flow.rest("harbor NOT doc03", "keyword", b_size=100)
    assert code == 200
    assert "doc03" not in flow.ids(found) and flow.ids(found)


@pytest.mark.parametrize("text", ["", "   ", "???", "- * ( )"])
def test_vector_search_without_a_word_is_refused(flow: Flow, text: str) -> None:  # noqa: F811
    until_ready(flow)
    flow.model.calls.clear()
    code, found = flow.rest(text, "vector")
    assert code == 400, found
    assert flow.model.calls == []


def test_vector_search_limits_are_as_before(flow: Flow) -> None:  # noqa: F811
    until_ready(flow)
    # More tokens than the model takes: the model embeds the beginning.
    words = "harbor " + " ".join(f"word{number}?" for number in range(80))
    code, found = flow.rest(words, "vector")
    assert code == 200, found
    assert flow.ids(found)
    # Longer than a search text may be.
    code, found = flow.rest("a" * 5000, "vector")
    assert code == 400
