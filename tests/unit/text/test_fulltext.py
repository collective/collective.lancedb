"""The enumeration core: leaf definition, expression values, completeness,
deadline, memo and rank order, against a stub source."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field

import pytest

from collective.lancedb.text import fulltext
from collective.lancedb.text.ast import Leaf
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.fulltext import INCOMPLETE
from collective.lancedb.text.fulltext import LANCE_TIMEOUT
from collective.lancedb.text.fulltext import ROW_BATCH
from collective.lancedb.text.fulltext import FullTextResult
from collective.lancedb.text.fulltext import LeafCall
from collective.lancedb.text.fulltext import enumerate_full_text
from collective.lancedb.text.syntax import parse_catalog_text

Hits = dict[str, float]


@dataclass
class StubSource:
    """ICU hits and ngram candidates per leaf, given as one or more calls.

    A call is (scores, evidence that no limit was hit). Rows map a UID to its
    normalized title and description.
    """

    icu: dict[str, list[tuple[Hits, bool]]] = field(default_factory=dict)
    ngram: dict[str, list[tuple[Hits, bool]]] = field(default_factory=dict)
    rows: dict[str, tuple[str, str]] = field(default_factory=dict)
    asked: list[tuple[str, str]] = field(default_factory=list)
    read: list[list[str]] = field(default_factory=list)
    on_call: list[object] = field(default_factory=list)

    def _calls(
        self, kind: str, leaf: Leaf, table: dict[str, list[tuple[Hits, bool]]]
    ) -> list[LeafCall]:
        self.asked.append((kind, leaf.text))

        def make(result: tuple[Hits, bool]) -> LeafCall:
            def call() -> tuple[dict[str, float], bool]:
                for hook in self.on_call:
                    hook()  # type: ignore[operator]
                return dict(result[0]), result[1]

            return call

        return [make(result) for result in table.get(leaf.text, [({}, True)])]

    def icu_calls(self, leaf: Leaf) -> Sequence[LeafCall]:
        return self._calls("icu", leaf, self.icu)

    def ngram_calls(self, leaf: Leaf) -> Sequence[LeafCall]:
        return self._calls("ngram", leaf, self.ngram)

    def read_title_description(
        self, uids: Sequence[str]
    ) -> list[tuple[str, tuple[str, str]]]:
        self.read.append(list(uids))
        return [(uid, self.rows[uid]) for uid in uids if uid in self.rows]


def icu_only(**leaves: set[str]) -> StubSource:
    return StubSource(
        icu={leaf: [(dict.fromkeys(uids, 1.0), True)] for leaf, uids in leaves.items()}
    )


def run(text: str, source: StubSource, **kwargs: float | None) -> FullTextResult:
    node = parse_catalog_text(text).node
    assert node is not None, text
    return enumerate_full_text(node, source=source, **kwargs)  # type: ignore[arg-type]


def test_leaf_is_icu_union_confirmed_ngram() -> None:
    source = StubSource(
        icu={"abc": [({"u1": 2.0}, True)]},
        ngram={"abc": [({"u1": 1.0, "u2": 1.0, "u3": 1.0, "u4": 1.0}, True)]},
        rows={
            "u2": ("xabcx", ""),  # title contains the leaf
            "u3": ("ab xbc", ""),  # every bigram, but not contiguous
            "u4": ("", "the abc in the description"),
        },
    )
    result = run("abc", source)
    assert result.complete
    assert set(result.ranks) == {"u1", "u2", "u4"}


def test_title_and_description_are_not_joined() -> None:
    source = StubSource(
        ngram={"ab": [({"u1": 1.0}, True)]},
        rows={"u1": ("xa", "bx")},
    )
    assert run("ab", source).ranks == {}


def test_icu_hits_are_not_read_again() -> None:
    source = StubSource(
        icu={"abc": [({"u1": 2.0}, True)]},
        ngram={"abc": [({"u1": 1.0, "u2": 1.0}, True)]},
        rows={"u1": ("abc", ""), "u2": ("abc", "")},
    )
    run("abc", source)
    assert source.read == [["u2"]]


def test_one_character_leaf_asks_icu_only() -> None:
    source = StubSource(
        icu={"a": [({"u1": 1.0}, True)]},
        ngram={"a": [({"u2": 1.0}, True)]},
        rows={"u2": ("a", "")},
    )
    assert set(run("a", source).ranks) == {"u1"}
    assert source.asked == [("icu", "a")]
    assert source.read == []


def test_rows_are_read_in_batches() -> None:
    uids = [f"u{i:05d}" for i in range(ROW_BATCH * 2 + 1)]
    source = StubSource(
        ngram={"ab": [(dict.fromkeys(uids, 1.0), True)]},
        rows={uid: ("ab", "") for uid in uids},
    )
    assert len(run("ab", source).ranks) == len(uids)
    assert [len(batch) for batch in source.read] == [ROW_BATCH, ROW_BATCH, 1]


A, B, C, D = {"1", "2", "3", "4"}, {"3", "4", "5"}, {"4", "6"}, {"2", "4"}

SEMANTICS = [
    ("a", A),
    ("a b", A & B),
    ("a AND b", A & B),
    ("a OR b", A | B),
    ("a AND NOT b", A - B),
    ("a -b", A - B),
    ("a NOT b", A - B),
    ("a AND NOT b AND NOT c", A - (B | C)),
    ("(a AND NOT b) OR c", (A - B) | C),
    ("a AND (b OR c) AND NOT d", (A & (B | C)) - D),
]


@pytest.mark.parametrize(("text", "expected"), SEMANTICS, ids=[t for t, _ in SEMANTICS])
def test_and_or_not_semantics(text: str, expected: set[str]) -> None:
    source = icu_only(a=A, b=B, c=C, d=D)
    result = run(text, source)
    assert result.complete
    assert set(result.ranks) == expected


def test_phrase_leaves_follow_the_same_semantics() -> None:
    source = icu_only(a=A, **{"b c": B})
    assert set(run('a AND NOT "b c"', source).ranks) == A - B
    assert set(run('a -"b c"', source).ranks) == A - B


def test_negated_leaf_uses_the_same_leaf_definition() -> None:
    # "bc" is true for u2 only through the confirmed ngram candidate; u3 is
    # an ngram candidate whose title does not contain "bc".
    source = StubSource(
        icu={"a": [({"u1": 1.0, "u2": 1.0, "u3": 1.0}, True)]},
        ngram={"bc": [({"u2": 1.0, "u3": 1.0}, True)]},
        rows={"u2": ("xbcx", ""), "u3": ("b c", "")},
    )
    assert set(run("a AND NOT bc", source).ranks) == {"u1", "u3"}


def test_empty_intersection_short_circuits() -> None:
    source = icu_only(a={"1"}, b={"2"}, c={"3"}, d={"1"})
    result = run("a AND b AND c AND NOT d", source)
    assert result == FullTextResult(complete=True)
    assert source.asked == [("icu", "a"), ("icu", "b")]

    source = icu_only(a=set(), b={"2"})
    run("a b", source)
    assert source.asked == [("icu", "a")]


def test_leaves_skipped_by_short_circuit_are_asked_before_ranking() -> None:
    # The AND is empty, but the OR is not: every positive leaf counts for
    # the rank, so b is asked too.
    source = icu_only(a=set(), b={"2"}, c={"1"})
    result = run("(a b) OR c", source)
    assert set(result.ranks) == {"1"}
    assert ("icu", "b") in source.asked


@pytest.mark.parametrize("kind", ["icu", "ngram"])
@pytest.mark.parametrize("text", ["ab", "x AND ab", "x AND NOT ab", "x OR ab"])
def test_one_incomplete_call_discards_everything(kind: str, text: str) -> None:
    source = StubSource(
        icu={"x": [({"u1": 1.0}, True)], "ab": [({"u1": 1.0}, True)]},
        ngram={"ab": [({"u2": 1.0}, True)]},
        rows={"u2": ("ab", "")},
    )
    table = source.icu if kind == "icu" else source.ngram
    table["ab"] = [*table["ab"], ({"u3": 1.0}, False)]
    result = run(text, source)
    assert result == FullTextResult(complete=False, reason=INCOMPLETE)
    assert result.ranks == {}


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.now


def test_deadline_discards_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(fulltext, "_clock", clock)
    source = icu_only(a={"1"}, b={"1"})

    def tick() -> None:
        clock.now += 10

    source.on_call.append(tick)
    # The first call ends at 110, past the deadline: nothing is returned.
    result = run("a b", source, deadline=105.0)
    assert result == FullTextResult(complete=False, reason=LANCE_TIMEOUT)

    # Passed during the last call: still discarded.
    clock.now = 100.0
    single = icu_only(a={"1"})
    single.on_call.append(tick)
    assert run("a", single, deadline=105.0).reason == LANCE_TIMEOUT

    clock.now = 100.0
    assert run("a b", icu_only(a={"1"}, b={"1"}), deadline=1000.0).complete


def test_deadline_is_checked_between_row_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(fulltext, "_clock", clock)
    uids = [f"u{i:05d}" for i in range(ROW_BATCH + 1)]
    source = StubSource(
        ngram={"ab": [(dict.fromkeys(uids, 1.0), True)]},
        rows={uid: ("ab", "") for uid in uids},
    )
    original = source.read_title_description

    def slow_read(batch: Sequence[str]) -> list[tuple[str, tuple[str, str]]]:
        clock.now += 10
        return original(batch)

    source.read_title_description = slow_read  # type: ignore[method-assign]
    result = run("ab", source, deadline=105.0)
    assert result.reason == LANCE_TIMEOUT
    assert len(source.read) == 1


def test_no_deadline_does_not_read_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(fulltext, "_clock", clock)
    assert run("a b", icu_only(a={"1"}, b={"1"}), deadline=None).complete
    assert clock.reads == 0


def test_each_leaf_is_asked_once() -> None:
    source = StubSource(
        icu={"ab": [({"1": 1.0}, True)], "cd": [({"1": 1.0, "2": 1.0}, True)]},
        ngram={"ab": [({"3": 1.0}, True)]},
        rows={"3": ("ab", "")},
    )
    run("(ab cd) OR (cd AND NOT ab) OR ab", source)
    assert sorted(source.asked) == [
        ("icu", "ab"),
        ("icu", "cd"),
        ("ngram", "ab"),
        ("ngram", "cd"),
    ]
    assert source.read == [["3"]]


def test_scores_of_several_calls_keep_the_maximum() -> None:
    source = StubSource(
        icu={"ab": [({"1": 1.0, "2": 5.0}, True), ({"1": 3.0, "2": 0.5}, True)]},
    )
    assert run("ab", source).ranks == {"2": 1, "1": 2}


def test_rank_key_order() -> None:
    source = StubSource(
        icu={
            "ab": [({"both_icu": 1.0, "one_icu_high": 9.0, "one_icu_low": 2.0}, True)],
            "cd": [({"both_icu": 1.0}, True)],
        },
        ngram={
            "ab": [
                (
                    {
                        "ng_two": 1.0,
                        "ng_one_high": 7.0,
                        "ng_one_low": 1.0,
                        "tie_b": 1.0,
                        "tie_a": 1.0,
                    },
                    True,
                )
            ],
            "cd": [({"ng_two": 1.0, "one_icu_low": 4.0}, True)],
        },
        rows={
            uid: ("ab cd", "")
            for uid in [
                "ng_two",
                "ng_one_high",
                "ng_one_low",
                "tie_a",
                "tie_b",
                "one_icu_low",
            ]
        },
    )
    result = run("ab OR cd", source)
    assert result.complete
    assert list(result.ranks) == [
        "both_icu",  # two leaves through ICU
        "one_icu_high",  # one leaf through ICU, higher ICU score
        "one_icu_low",  # one ICU leaf, then one ngram-only leaf
        "ng_two",  # no ICU leaf, two ngram-only leaves
        "ng_one_high",
        "ng_one_low",
        "tie_a",  # equal keys: by UID
        "tie_b",
    ]
    assert list(result.ranks.values()) == list(range(1, 9))


def test_negated_leaves_do_not_count_for_the_rank() -> None:
    source = icu_only(a={"1", "2"}, b={"3"})
    source.icu["a"] = [({"1": 1.0, "2": 2.0}, True)]
    source.icu["b"] = [({"1": 50.0, "3": 1.0}, True)]
    result = run("a AND NOT b", source)
    assert result.ranks == {"2": 1}


def test_result_invariants() -> None:
    with pytest.raises(ValueError):
        FullTextResult(complete=True, reason=INCOMPLETE)
    with pytest.raises(ValueError):
        FullTextResult(complete=False)
    with pytest.raises(ValueError):
        FullTextResult(complete=False, ranks={"1": 1}, reason=INCOMPLETE)


def test_phrase_leaf_matches_its_text_in_the_title() -> None:
    source = StubSource(
        ngram={"a b": [({"1": 1.0, "2": 1.0}, True)]},
        rows={"1": ("xa bx", ""), "2": ("a  b", "")},
    )
    node: TextQuery = Phrase("a b")
    assert set(enumerate_full_text(node, source=source).ranks) == {"1"}
    assert Term("ab") != Phrase("ab")


def test_scores_tell_what_decided_each_rank() -> None:
    source = StubSource(
        icu={"ab": [({"one": 2.5, "two": 0.0}, True)], "cd": [({"two": 1.5}, True)]},
    )
    node = parse_catalog_text("ab OR cd").node
    assert node is not None
    found = enumerate_full_text(node, source=source, with_scores=True)  # type: ignore[arg-type]
    assert found.ranks == {"two": 1, "one": 2}
    # The values the ranking compared, signs as they are (zero included).
    assert dict(found.scores) == {"two": (2, 1.5, 0, 0.0), "one": (1, 2.5, 0, 0.0)}


def test_an_ordinary_search_keeps_no_scores() -> None:
    source = StubSource(icu={"ab": [({"one": 2.5, "two": 1.0}, True)]})
    found = run("ab", source)
    assert found.ranks == {"one": 1, "two": 2}
    assert dict(found.scores) == {}
