"""The definition of a match, checked on a real table.

For a positive leaf x: R_x = I_x | (N_x & Mtd_x), where I_x are the ICU
matches, N_x the ngram candidates and Mtd_x the rows whose normalized title
or description contains the leaf. The reference used here does not use the
ngram candidates: a leaf of two or more characters is I_x | Mtd_x over every
row, a one-character leaf is I_x alone. I_x comes from the product's own ICU
queries, so the fixed examples also check it by hand.
"""

from __future__ import annotations

import dataclasses
import random
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest
from tests.versions import EVERY_UID
from tests.versions import TEST_VERSION

from collective.lancedb.backend import fts
from collective.lancedb.backend.embedded import EmbeddedBackend
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.predicate import compile_predicate
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import MaintenancePolicy
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.rows import document_row
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.text.ast import All
from collective.lancedb.text.ast import AnyOf
from collective.lancedb.text.ast import Leaf
from collective.lancedb.text.ast import Not
from collective.lancedb.text.ast import Phrase
from collective.lancedb.text.ast import Term
from collective.lancedb.text.ast import TextQuery
from collective.lancedb.text.fulltext import INCOMPLETE
from collective.lancedb.text.normalize import normalize_for_match
from collective.lancedb.text.syntax import parse_catalog_text

pytestmark = pytest.mark.lancedb

SITE = "/sites/My-Site"
TABLE = documents_table_name(SITE)
NOW = datetime(2026, 4, 11, tzinfo=UTC)
ALL = Predicate(site_id=SITE, acl=UNRESTRICTED, dates=ANY_TIME)


@dataclasses.dataclass
class Doc:
    uid: str
    title: str = ""
    description: str | None = None
    body: str = ""
    acl: tuple[str, ...] = ("Anonymous",)


class Lance:
    def __init__(self, uri: Path) -> None:
        self.uri = uri
        self.backend = EmbeddedBackend(uri)
        self.backend.ensure_table(TABLE)
        self.docs: dict[str, Doc] = {}
        self.generation = 0

    def write(self, *docs: Doc) -> None:
        self.generation += 1
        records = tuple(
            DocumentRecord(
                SITE,
                doc.uid,
                f"{self.generation:016x}",
                doc.title,
                doc.description,
                doc.body,
                FilterColumns(doc.acl, None, None),
                body_version=TEST_VERSION,
                body_contract=BODY_CONTRACT,
            )
            for doc in docs
        )
        self.backend.apply(TABLE, WriteBatch(upserts=records, indexed_at=NOW))
        self.docs.update({doc.uid: doc for doc in docs})

    def match(self, query: str | TextQuery, predicate: Predicate = ALL) -> set[str]:
        node = parse_catalog_text(query).node if isinstance(query, str) else query
        assert node is not None, query
        result = self.backend.match_uids(TABLE, predicate, node, current=EVERY_UID)
        assert result.complete, result
        return set(result.ranks)

    def source(self, predicate: Predicate = ALL) -> fts.LanceFullTextSource:
        handle = self.backend._handle(TABLE)
        return fts.LanceFullTextSource(handle, predicate, EVERY_UID)

    def icu(self, leaf: Leaf) -> set[str]:
        found: set[str] = set()
        for call in self.source().icu_calls(leaf):
            scores, unlimited = call()
            assert unlimited
            found |= set(scores)
        return found

    def reference(self, leaf: Leaf) -> set[str]:
        icu = self.icu(leaf)
        if len(leaf.text) == 1:
            return icu
        substring = {
            uid
            for uid, doc in self.docs.items()
            if leaf.text in normalize_for_match(doc.title)
            or leaf.text in normalize_for_match(doc.description)
        }
        return icu | substring

    def reference_of(self, node: TextQuery) -> set[str]:
        if isinstance(node, Term | Phrase):
            return self.reference(node)
        if isinstance(node, AnyOf):
            return set().union(*(self.reference_of(child) for child in node.nodes))
        assert isinstance(node, All)
        positive = [c for c in node.nodes if not isinstance(c, Not)]
        result = set.intersection(*(self.reference_of(c) for c in positive))
        for child in node.nodes:
            if isinstance(child, Not):
                result -= self.reference(child.node)
        return result


@pytest.fixture
def lance(tmp_path: Path) -> Iterator[Lance]:
    instance = Lance(tmp_path / "lancedb")
    yield instance
    instance.backend.close()


def leaf(text: str) -> Leaf:
    node = parse_catalog_text(text).node
    assert isinstance(node, Term | Phrase), text
    return node


# --- the definition on fixed and generated rows ------------------------------

FIXED = [
    Doc("ends", title="xabc"),
    Doc("starts", title="abcd"),
    Doc("split", title="ab xbc"),
    Doc("desc", description="the abc in a description"),
    Doc("body", body="abc as a word"),
    Doc("inner", body="xabcx inside a longer token"),
    Doc("cat", title="category"),
    Doc("other", title="unrelated", body="nothing here"),
    # A two-character leaf with one bigram, found through the title only.
    Doc("xaby", title="xaby"),
]


def test_reference_equals_product_on_fixed_examples(lance: Lance) -> None:
    lance.write(*FIXED)
    # Marked by hand: the substring of the title or the description, the
    # token of the body, not a token inside a longer one.
    assert lance.match("abc") == {"ends", "starts", "desc", "body"}
    assert "xaby" in lance.match("ab")
    for text in ["abc", "ab", "xbc", '"ab x"', "cat", "ego", '"the abc"']:
        assert lance.match(text) == lance.reference(leaf(text)), text
    for text in ["abc OR cat", "abc -xbc", "abc AND NOT body", "(abc -ab) OR cat"]:
        node = parse_catalog_text(text).node
        assert node is not None
        assert lance.match(node) == lance.reference_of(node), text


def test_one_character_leaf_is_token_only(lance: Lance) -> None:
    lance.write(
        Doc("P", title="category", body="no such token"),
        Doc("Q", body="plan a"),
        Doc("tokyo", title="\u6771\u4eac\u90fd"),
        Doc("kyo", body="\u4eac \u306e \u753a"),
    )
    assert lance.match("a") == {"Q"}
    assert lance.match("at") == {"P"}
    assert lance.match("\u4eac") == {"kyo"}


SYLLABLES = [
    *"abcdefgh",
    "ab",
    "ca",
    "\u6771\u4eac",
    "\u4eac\u90fd",
    "\u3042",
    "\u3044",
    "\u304b\u304d",
    " ",
    " ",
    "-",
    ".",
    "\uff21",
    "\u00e9",
]


def generated_text(rng: random.Random, low: int, high: int) -> str:
    return "".join(rng.choices(SYLLABLES, k=rng.randint(low, high)))


def test_reference_equals_product_on_generated_rows(lance: Lance) -> None:
    rng = random.Random(41)
    docs = [
        Doc(
            f"g{i:04d}",
            title=generated_text(rng, 2, 12),
            description=generated_text(rng, 2, 12) if rng.random() < 0.7 else None,
            body=generated_text(rng, 3, 20),
        )
        for i in range(1500)
    ]
    lance.write(*docs)
    leaves: list[Leaf] = []
    while len(leaves) < 40:
        doc = rng.choice(docs)
        source = normalize_for_match(rng.choice([doc.title, doc.description or ""]))
        if not source:
            continue
        length = rng.randint(1, min(5, len(source)))
        start = rng.randint(0, len(source) - length)
        parsed = parse_catalog_text(f'"{source[start : start + length]}"').node
        if isinstance(parsed, Term | Phrase) and parsed not in leaves:
            leaves.append(parsed)
    assert any(len(x.text) == 1 for x in leaves)
    mismatches = [x.text for x in leaves if lance.match(x) != lance.reference(x)]
    assert not mismatches


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("\u306b\u3064\u3044\u3066", 3),
        ("\u3042\u3042\u3042\u3042", 1),
        ("foo-bar", 6),
        ("ab", 1),
    ],
)
def test_ngram_query_has_one_must_clause_per_bigram(text: str, count: int) -> None:
    from lancedb.query import BooleanQuery
    from lancedb.query import MatchQuery
    from lancedb.query import Occur

    node = leaf(text)
    query = fts.ngram_query(node)
    assert isinstance(query, BooleanQuery)
    columns = []
    for occur, per_column in query.queries:
        assert occur == Occur.SHOULD
        assert isinstance(per_column, BooleanQuery)
        clauses = per_column.queries
        assert len(clauses) == count
        assert all(o == Occur.MUST and isinstance(q, MatchQuery) for o, q in clauses)
        assert {q.query for _, q in clauses} == set(fts.leaf_bigrams(node))
        assert {len(q.query) for _, q in clauses} == {2}
        (column,) = {q.column for _, q in clauses}
        columns.append(column)
    assert columns == list(fts.NGRAM_COLUMNS)
    assert set(fts.leaf_bigrams(node)) == {
        node.text[i : i + 2] for i in range(len(node.text) - 1)
    }


def test_one_character_leaf_has_no_ngram_query() -> None:
    assert fts.ngram_query(leaf("a")) is None


def test_body_matches_tokens_only(lance: Lance) -> None:
    lance.write(Doc("body", body="a telescopic view"), Doc("title", title="telescopic"))
    assert lance.match("sco") == {"title"}
    assert lance.match("telescopic") == {"body", "title"}


def test_japanese_examples(lance: Lance) -> None:
    lance.write(
        Doc(
            "body",
            body="\u6771\u4eac\u90fd\u306e\u5929\u6c17\u306f\u6674\u308c\u3067\u3059",
        ),
        Doc("title", title="\u6771\u4eac\u90fd\u5e81"),
        Doc("odd", title="\u65b0\u4eac\u90fd\u5e81\u820e"),
        Doc("repeat", title="x\u3042\u3042\u3042\u3042x"),
        Doc("short", title="\u3042\u3042"),
    )
    assert lance.match("\u5929\u6c17") == {"body"}
    assert lance.match("\u4eac\u90fd") == {"title", "odd"}
    assert lance.match("\u4eac\u90fd\u5e81") == {"title", "odd"}
    assert lance.match("\u3042\u3042\u3042\u3042") == {"repeat"}


def test_phrase_is_adjacent(lance: Lance) -> None:
    lance.write(
        Doc("adjacent", body="alpha beta gamma"),
        Doc("reversed", body="beta alpha"),
        Doc("between", body="alpha x beta"),
        Doc("columns", title="alpha", body="beta"),
    )
    assert lance.match('"alpha beta"') == {"adjacent"}


def test_symbol_joined_word(lance: Lance) -> None:
    lance.write(
        Doc("title", title="xfoo-barx"),
        Doc("body", body="the foo-bar thing"),
        Doc("spaced", body="foo bar"),
        Doc("reversed", body="bar foo"),
    )
    assert parse_catalog_text("foo-bar").node == Phrase("foo-bar")
    assert lance.match("foo-bar") == {"title", "body", "spaced"}


def test_ascii_folding_adds_rows_through_icu(lance: Lance) -> None:
    lance.write(Doc("body", body="un caf\u00e9 noir"), Doc("title", title="caf\u00e9"))
    assert lance.match("cafe") == {"body", "title"}
    assert lance.match("caf") == {"title"}
    assert lance.match("afe") == set()


def test_negation_fixed_examples(lance: Lance) -> None:
    lance.write(
        Doc("X", body="alpha concatenate"),
        Doc("Y", body="alpha cat"),
    )
    assert lance.match("alpha AND NOT cat") == {"X"}


class Spy:
    """Wraps a table handle and records what the full-text source asks."""

    def __init__(self, handle: Any, log: list[tuple[str, Any]]) -> None:
        self._handle = handle
        self._log = log

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def search(self, *args: Any, **kwargs: Any) -> Any:
        kind = "fts" if args else "rows"
        return _SpyQuery(self._handle.search(*args, **kwargs), kind, self._log)


class _SpyQuery:
    def __init__(self, query: Any, kind: str, log: list[tuple[str, Any]]) -> None:
        self._query = query
        self._kind = kind
        self._log = log

    def where(self, where: str, **kwargs: Any) -> _SpyQuery:
        self._log.append((f"{self._kind}:where", where))
        return _SpyQuery(self._query.where(where, **kwargs), self._kind, self._log)

    def select(self, columns: list[str]) -> _SpyQuery:
        self._log.append((f"{self._kind}:select", tuple(columns)))
        return _SpyQuery(self._query.select(columns), self._kind, self._log)

    def limit(self, limit: Any) -> _SpyQuery:
        return _SpyQuery(self._query.limit(limit), self._kind, self._log)

    def to_arrow(self) -> Any:
        result = self._query.to_arrow()
        self._log.append((f"{self._kind}:uids", set(result["uid"].to_pylist())))
        return result

    def to_list(self) -> Any:
        result = self._query.to_list()
        self._log.append((f"{self._kind}:uids", {row["uid"] for row in result}))
        return result


@pytest.fixture
def spied(lance: Lance, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    log: list[tuple[str, Any]] = []
    original = fts.LanceFullTextSource.__init__

    def init(self: Any, handle: Any, predicate: Predicate, current: Any) -> None:
        log.append(("source", predicate))
        original(self, Spy(handle, log), predicate, current)

    monkeypatch.setattr(fts.LanceFullTextSource, "__init__", init)
    return log


def test_one_character_leaf_asks_icu_only(
    lance: Lance, spied: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    lance.write(Doc("Q", title="a cat", body="plan a"))
    asked: list[str] = []
    original = fts.LanceFullTextSource.ngram_calls

    def ngram_calls(self: Any, node: Leaf) -> Any:
        asked.append(node.text)
        return original(self, node)

    monkeypatch.setattr(fts.LanceFullTextSource, "ngram_calls", ngram_calls)
    assert lance.match("a") == {"Q"}
    assert asked == []
    assert not [entry for entry in spied if entry[0].startswith("rows:")]


def test_row_stage_reads_no_body_column(
    lance: Lance, spied: list[tuple[str, Any]]
) -> None:
    # The version columns are read to check each row, never the body.
    assert fts.ROW_STAGE_COLUMNS == (
        "uid",
        "title_ng",
        "description_ng",
        "body_version",
        "body_contract",
    )
    lance.write(Doc("t", title="xabcx", body="abc"), Doc("u", title="abcabc"))
    assert lance.match("abc") == {"t", "u"}
    selected = [cols for kind, cols in spied if kind == "rows:select"]
    assert selected == [fts.ROW_STAGE_COLUMNS]
    assert [cols for kind, cols in spied if kind == "fts:select"]
    assert all(
        cols == fts.MATCH_COLUMNS for kind, cols in spied if kind == "fts:select"
    )


def test_every_call_is_prefiltered(lance: Lance, spied: list[tuple[str, Any]]) -> None:
    private = [
        Doc(f"p{i}", title="secret abc", body="alpha cat abc", acl=("group:x",))
        for i in range(60)
    ]
    public = [
        Doc("open", title="public abc", body="alpha abc"),
        # Matches "abc" only through the title substring: the row stage runs.
        Doc("inner", title="xabcx", body="alpha"),
    ]
    lance.write(*private, *public)
    anonymous = Predicate(site_id=SITE, acl=Tokens(("Anonymous",)), dates=ANY_TIME)
    assert lance.match("abc alpha -cat -ret", anonymous) == {"open", "inner"}
    expected = compile_predicate(anonymous)
    fts_filters = [where for kind, where in spied if kind == "fts:where"]
    assert fts_filters and all(where == expected for where in fts_filters)
    row_filters = [where for kind, where in spied if kind == "rows:where"]
    assert row_filters
    assert all(
        where == compile_predicate(dataclasses.replace(anonymous, uids=("inner",)))
        for where in row_filters
    )
    received = set().union(*(uids for kind, uids in spied if kind.endswith(":uids")))
    assert received <= {"open", "inner"}


def test_limit_is_row_count_plus_one(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    lance.write(*(Doc(f"u{i}", body="kumquat") for i in range(5)))
    assert lance.source().limit == lance.backend.count_rows(TABLE) + 1
    assert len(lance.match("kumquat")) == 5

    original = fts.LanceFullTextSource.__init__

    def init(self: Any, handle: Any, predicate: Predicate, current: Any) -> None:
        original(self, handle, predicate, current)
        self.limit = 5  # as many as the matches: no evidence of completeness

    monkeypatch.setattr(fts.LanceFullTextSource, "__init__", init)
    result = lance.backend.match_uids(TABLE, ALL, Term("kumquat"), current=EVERY_UID)
    assert (result.complete, result.reason, dict(result.ranks)) == (
        False,
        INCOMPLETE,
        {},
    )


def test_rows_written_after_the_index_are_found(lance: Lance) -> None:
    lance.write(
        Doc("kept", title="\u53e4\u3044\u984c", body="base text"),
        Doc("updated", title="\u53e4\u3044\u984c\u540d", body="old mango text"),
        Doc("deleted", title="\u6d88\u3048\u308b\u984c", body="doomed lychee"),
    )
    lance.backend.maintain(TABLE, MaintenancePolicy(retention_seconds=900))
    assert lance.backend.unindexed_rows(TABLE) == 0
    lance.write(
        Doc("added", title="\u65b0\u3057\u3044\u984c", body="fresh kiwi"),
        Doc("updated", title="\u65b0\u3057\u3044\u540d\u524d", body="new papaya text"),
    )
    lance.generation += 1
    lance.backend.apply(
        TABLE,
        WriteBatch(
            deletes=(Tombstone(SITE, "deleted", f"{lance.generation:016x}"),),
            indexed_at=NOW,
        ),
    )
    assert lance.backend.unindexed_rows(TABLE) > 0
    assert lance.match("kiwi") == {"added"}
    assert lance.match("papaya") == {"updated"}
    assert lance.match("mango") == set()
    assert lance.match("lychee") == set()
    assert lance.match('"fresh kiwi"') == {"added"}
    assert lance.match("\u65b0\u3057\u3044") == {"added", "updated"}
    assert lance.match("\u53e4\u3044") == {"kept"}
    assert lance.match("\u6d88\u3048\u308b") == set()


def _vanish_open_version(uri: Path) -> None:
    """Make the files of older versions disappear, as a cleanup in another
    process does."""
    table = lancedb.connect(str(uri)).open_table(TABLE)
    for number in range(20):
        record = DocumentRecord(
            SITE,
            f"w{number}",
            "0" * 15 + "1",
            "filler",
            None,
            "filler",
            FilterColumns(("Anonymous",), None, None),
            body_version=TEST_VERSION,
            body_contract=BODY_CONTRACT,
        )
        table.add(
            pa.Table.from_pylist([document_row(record, NOW)], schema=table_schema())
        )
    table.to_lance().optimize.compact_files(defer_index_remap=False)
    table.checkout_latest()
    table.to_lance().cleanup_old_versions(
        older_than=timedelta(0), delete_unverified=True
    )


def test_vanished_version_is_retried_once(lance: Lance) -> None:
    for number in range(6):
        lance.write(Doc(f"u{number}", body="kumquat"))
    version = lance.backend.version(TABLE)
    _vanish_open_version(lance.uri)
    assert lance.match("kumquat") == {f"u{n}" for n in range(6)}
    assert lance.backend.version(TABLE) > version


def test_second_vanished_read_raises_backend_read_error(
    lance: Lance, monkeypatch: pytest.MonkeyPatch
) -> None:
    lance.write(Doc("u0", body="kumquat"))
    calls = 0

    def vanished(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise RuntimeError("lance error: Not found: /gone/data/file.lance")

    monkeypatch.setattr(fts.LanceFullTextSource, "icu_calls", vanished)
    with pytest.raises(BackendReadError):
        lance.backend.match_uids(TABLE, ALL, Term("kumquat"), current=EVERY_UID)
    assert calls == 2


def test_title_boost_ranks_single_token_leaves(lance: Lance) -> None:
    # Without the column weights the short body would score higher: BM25
    # favours the shorter field.
    lance.write(
        Doc("title", title="zebra " + "filler " * 6, body="other words here"),
        Doc("body", title="other words", body="zebra"),
    )
    result = lance.backend.match_uids(TABLE, ALL, Term("zebra"), current=EVERY_UID)
    assert list(result.ranks) == ["title", "body"]
