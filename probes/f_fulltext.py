"""Probe F: full-text behaviours the keyword search relies on (P1 to P8).

Synthetic data only. The derived columns hold the values of the package's
own normalize_for_match, and the indexes use the settings of the package's
full-text table: ICU on title, description and body; ngram 2 to 3 on title and
description. The pass criteria were fixed before the first run.

    uv run --project probes --group pair-0.41 python probes/f_fulltext.py
"""

from __future__ import annotations

import random
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
from lancedb.query import BooleanQuery
from lancedb.query import MatchQuery
from lancedb.query import Occur
from lancedb.query import PhraseQuery

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from common import write_result

from collective.lancedb.text.normalize import normalize_for_match

ICU_COLUMNS = ("title_icu", "description_icu", "body_icu")
NGRAM_COLUMNS = ("title_ng", "description_ng")
ICU_OPTIONS: dict[str, Any] = {
    "base_tokenizer": "icu",
    "max_token_length": 255,
    "lower_case": True,
    "ascii_folding": True,
    "with_position": True,
    "stem": False,
    "remove_stop_words": False,
}
NGRAM_OPTIONS: dict[str, Any] = {
    "base_tokenizer": "ngram",
    "ngram_min_length": 2,
    "ngram_max_length": 3,
    "prefix_only": False,
    "lower_case": True,
    "ascii_folding": True,
    "with_position": True,
    "stem": False,
    "remove_stop_words": False,
}
LIVE = "is_deleted = false AND array_has_any(allowed_roles_and_users, ['Anonymous'])"

SCHEMA = pa.schema(
    [
        pa.field("site_id", pa.string(), nullable=False),
        pa.field("uid", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("description", pa.string(), nullable=True),
        pa.field("body", pa.string(), nullable=False),
        pa.field("allowed_roles_and_users", pa.list_(pa.string()), nullable=False),
        pa.field("is_deleted", pa.bool_(), nullable=False),
        pa.field("title_icu", pa.string(), nullable=True),
        pa.field("description_icu", pa.string(), nullable=True),
        pa.field("body_icu", pa.string(), nullable=True),
        pa.field("title_ng", pa.string(), nullable=True),
        pa.field("description_ng", pa.string(), nullable=True),
    ]
)


def row(
    uid: str,
    *,
    title: str = "",
    description: str | None = "",
    body: str = "",
    acl: tuple[str, ...] = ("Anonymous",),
    deleted: bool = False,
) -> dict[str, Any]:
    def derived(value: str | None) -> str | None:
        return None if value is None else normalize_for_match(value)

    return {
        "site_id": "probe",
        "uid": uid,
        "title": title,
        "description": description,
        "body": body,
        "allowed_roles_and_users": list(acl),
        "is_deleted": deleted,
        "title_icu": derived(title),
        "description_icu": derived(description),
        "body_icu": derived(body),
        "title_ng": derived(title),
        "description_ng": derived(description),
    }


def make_table(db: Any, name: str, rows: list[dict[str, Any]]) -> Any:
    table = db.create_table(name, pa.Table.from_pylist(rows, schema=SCHEMA))
    for column in ICU_COLUMNS:
        table.create_fts_index(column, name=f"{column}_idx", **ICU_OPTIONS)
    for column in NGRAM_COLUMNS:
        table.create_fts_index(column, name=f"{column}_idx", **NGRAM_OPTIONS)
    return table


def run_fts(
    table: Any, query: Any, where: str | None = LIVE, limit: int | None = None
) -> Any:
    search = table.search(query, query_type="fts")
    if where is not None:
        search = search.where(where, prefilter=True)
    return search.select(["uid"]).limit(limit or table.count_rows() + 1).to_arrow()


def uids(result: Any) -> set[str]:
    return set(result.column("uid").to_pylist())


def is_word_character(char: str) -> bool:
    return unicodedata.category(char)[0] in "LNM"


def icu_query(table: Any, leaf: str, phrase: bool) -> tuple[Any, int]:
    """The ICU query of a leaf, as the package builds it."""
    tokens = list(table.tokenize(leaf, column="body_icu"))
    if not tokens:
        return None, 0
    clauses = []
    for column in ICU_COLUMNS:
        if phrase or len(tokens) > 1:
            clauses.append((Occur.SHOULD, PhraseQuery(leaf, column, slop=0)))
        else:
            clauses.append((Occur.SHOULD, MatchQuery(leaf, column)))
    return BooleanQuery(clauses), len(tokens)


def bigrams(leaf: str) -> list[str]:
    return list(dict.fromkeys(leaf[i : i + 2] for i in range(len(leaf) - 1)))


def ngram_query(leaf: str) -> Any:
    per_column = [
        (
            Occur.SHOULD,
            BooleanQuery(
                [(Occur.MUST, MatchQuery(gram, column)) for gram in bigrams(leaf)]
            ),
        )
        for column in NGRAM_COLUMNS
    ]
    return BooleanQuery(per_column)


# --- P1, P2, P5: ICU on normalized values ---------------------------------

P1_ROWS = [
    row(
        "j1", body="\u6771\u4eac\u90fd\u306e\u5929\u6c17\u306f\u6674\u308c\u3067\u3059"
    ),
    row("j2", title="\u660e\u65e5\u306e\u5929\u6c17"),
    row("j3", body="\u6771\u4eac \u30bf\u30ef\u30fc"),
    row("e1", body="Plone conference in Tokyo"),
    row("e2", title="The PLONE Foundation"),
    row("e3", description="abc def"),
    row("f1", body="\uff21\uff22\uff23\u5546\u4e8b"),
    row(
        "f2",
        title="\uff37\uff49\uff4e\uff44\uff4f\uff57\uff53 \uff12\uff10\uff12\uff16",
    ),
    row("s1", body="Die Stra\u00dfe ist lang"),
    row("s2", title="STRASSE"),
    row("c1", body="a caf\u00e9 latte"),
    row("p1", body="alpha beta gamma"),
    row("p2", body="beta alpha"),
    row("p3", body="alpha x beta"),
    row("p4", title="alpha", body="beta"),
]

# leaf text (normalized), is phrase, expected rows
P1_LEAVES: list[tuple[str, bool, set[str]]] = [
    ("\u5929\u6c17", False, {"j1", "j2"}),
    ("\u6771\u4eac", False, {"j1", "j3"}),
    ("\u90fd", False, {"j1"}),
    ("plone", False, {"e1", "e2"}),
    ("tokyo", False, {"e1"}),
    ("abc", False, {"e3", "f1"}),
    ("windows", False, {"f2"}),
    ("2026", False, {"f2"}),
    ("strasse", False, {"s1", "s2"}),
    ("cafe", False, {"c1"}),
    ("caf\u00e9", False, {"c1"}),
    ("conf", False, set()),
    ("conference in", True, {"e1"}),
    ("\u6771\u4eac\u30bf\u30ef\u30fc", False, {"j3"}),
    ("alpha beta", True, {"p1"}),
]


def probe_icu(db: Any) -> dict[str, Any]:
    table = make_table(db, "icu", P1_ROWS)
    p1: list[dict[str, Any]] = []
    p5: list[dict[str, Any]] = []
    for leaf, phrase, expected in P1_LEAVES:
        assert normalize_for_match(leaf) == leaf, leaf
        query, count = icu_query(table, leaf, phrase)
        found = uids(run_fts(table, query)) if query is not None else set()
        p1.append(
            {
                "leaf": leaf,
                "phrase": phrase,
                "tokens": count,
                "expected": sorted(expected),
                "found": sorted(found),
                "pass": found == expected,
            }
        )
        token_sets = {
            column: [t.text for t in table.tokenize(leaf, column=column)]
            for column in ICU_COLUMNS
        }
        same_tokens = len({tuple(v) for v in token_sets.values()}) == 1
        p5.append(
            {
                "leaf": leaf,
                "tokens": token_sets["body_icu"],
                "same_tokens_on_every_icu_column": same_tokens,
                "pass": same_tokens
                and found == expected
                and (count > 0 or not expected),
            }
        )
    phrase_rows = uids(run_fts(table, icu_query(table, "alpha beta", True)[0]))
    return {
        "P1": {"pass": all(item["pass"] for item in p1), "leaves": p1},
        "P2": {
            "pass": phrase_rows == {"p1"},
            "expected": ["p1"],
            "found": sorted(phrase_rows),
        },
        "P5": {"pass": all(item["pass"] for item in p5), "leaves": p5},
    }


# --- P3: ngram on Japanese titles ------------------------------------------

P3_TITLES = {
    "t1": "\u6771\u4eac\u90fd\u5e81",
    "t2": "\u4eac\u90fd\u5e9c",
    "t3": "\u5927\u962a\u5e9c",
    "t4": "\u6771\u4eac\u30bf\u30ef\u30fc",
    "t5": "\u5927\u962a\u3068\u4eac\u90fd",
    "t6": "\u306a\u306b\u3082\u306a\u3057",
}


def probe_ngram_japanese(db: Any) -> dict[str, Any]:
    table = make_table(db, "ngram_ja", [row(u, title=t) for u, t in P3_TITLES.items()])
    words = []
    for word in ("\u4eac\u90fd", "\u6771\u4eac", "\u5927\u962a", "\u90fd\u5e81"):
        expected = {u for u, t in P3_TITLES.items() if word in normalize_for_match(t)}
        found = uids(run_fts(table, MatchQuery(word, "title_ng")))
        words.append(
            {
                "word": word,
                "expected": sorted(expected),
                "found": sorted(found),
                "pass": found == expected,
            }
        )
    return {"P3": {"pass": all(w["pass"] for w in words), "words": words}}


# --- P4: bigram MUST is an intersection and keeps every substring match ----

KANA = list(
    "\u3042\u3044\u3046\u3048\u304a\u304b\u304d\u304f\u3051\u3053\u3055\u3057\u3059\u305b\u305d\u305f\u3061\u3064\u3066\u3068\u306a\u306b\u306c\u306d\u306e\u306f\u3072\u3075\u3078\u307b\u307e\u307f\u3080\u3081\u3082\u3084\u3086\u3088\u3089\u308a\u308b\u308c\u308d\u308f\u3092\u3093\u304c\u304e\u3050\u3052\u3054\u3056\u3058\u305a\u305c\u305e\u30a2\u30a4\u30a6\u30a8\u30aa\u30ab\u30ad\u30af\u30b1\u30b3\u30b5\u30b7\u30b9\u30bb\u30bd\u30bf\u30c1\u30c4\u30c6\u30c8"
)
KANJI = list(
    "\u6771\u4eac\u90fd\u5927\u962a\u5e9c\u5e02\u753a\u6751\u5c71\u5ddd\u7530\u4e2d\u672c\u65e5\u6708\u5e74\u4eba\u5b66\u6821\u4f1a\u793e"
)
LATIN = list("abcdefghijklmnopqrstuvwxyz")
DIGITS = list("0123456789")
SYMBOLS = [" ", "-", ".", "+", "/", "&"]


def synthetic_text(rng: random.Random, low: int, high: int) -> str:
    pieces = []
    for _ in range(rng.randint(low, high)):
        group = rng.choices(
            [KANA, KANJI, LATIN, DIGITS, SYMBOLS], weights=[4, 2, 4, 1, 2]
        )[0]
        pieces.append(rng.choice(group))
    return "".join(pieces)


def probe_bigram_must(db: Any, rows: int = 2000, leaves: int = 300) -> dict[str, Any]:
    rng = random.Random(20261117)
    data = []
    for i in range(rows):
        description = synthetic_text(rng, 5, 40) if rng.random() < 0.8 else None
        data.append(
            row(f"g{i:05d}", title=synthetic_text(rng, 4, 30), description=description)
        )
    table = make_table(db, "bigram", data)
    values = [(r["uid"], r["title_ng"] or "", r["description_ng"] or "") for r in data]

    chosen: list[str] = []
    crossing = 0
    while len(chosen) < leaves:
        _, title, description = rng.choice(values)
        source = rng.choice([title, description]) or title
        if len(source) < 2:
            continue
        length = rng.randint(2, min(8, len(source)))
        start = rng.randint(0, len(source) - length)
        leaf = normalize_for_match(source[start : start + length])
        if len(leaf) < 2 or leaf in chosen:
            continue
        crosses = any(not is_word_character(c) for c in leaf)
        # At least a third of the leaves cross a space or a symbol.
        if not crosses and len(chosen) - crossing >= leaves * 2 // 3:
            continue
        chosen.append(leaf)
        crossing += crosses

    missing: list[dict[str, Any]] = []
    not_intersection: list[dict[str, Any]] = []
    for leaf in chosen:
        grams = bigrams(leaf)
        candidates = uids(run_fts(table, ngram_query(leaf)))
        substring = {u for u, t, d in values if leaf in t or leaf in d}
        all_grams = {
            u
            for u, t, d in values
            if all(g in t for g in grams) or all(g in d for g in grams)
        }
        if substring - candidates:
            missing.append({"leaf": leaf, "rows": sorted(substring - candidates)[:5]})
        if candidates - all_grams:
            not_intersection.append(
                {"leaf": leaf, "rows": sorted(candidates - all_grams)[:5]}
            )
    return {
        "P4": {
            "pass": not missing and not not_intersection,
            "rows": rows,
            "leaves": len(chosen),
            "leaves_crossing_space_or_symbol": crossing,
            "violations_missing_substring_rows": len(missing),
            "violations_not_an_intersection": len(not_intersection),
            "examples_missing": missing[:10],
            "examples_not_intersection": not_intersection[:10],
        }
    }


# --- P6: prefiltered FTS with the limit "rows + 1" ---------------------------


def probe_prefilter(db: Any, rows: int = 5000, staff: int = 1234) -> dict[str, Any]:
    rng = random.Random(6)
    staff_rows = set(rng.sample(range(rows), staff))
    data = [
        row(
            f"r{i:05d}",
            body=f"common word {i}",
            acl=("group:staff",) if i in staff_rows else ("Anonymous",),
        )
        for i in range(rows)
    ]
    table = make_table(db, "prefilter", data)
    limit = table.count_rows() + 1
    result = (
        table.search(MatchQuery("common", "body_icu"), query_type="fts")
        .where(
            "array_has_any(allowed_roles_and_users, ['group:staff'])", prefilter=True
        )
        .select(["uid"])
        .limit(limit)
        .to_arrow()
    )
    expected = {f"r{i:05d}" for i in staff_rows}
    found = uids(result)
    return {
        "P6": {
            "pass": "_score" in result.column_names
            and "uid" in result.column_names
            and found == expected
            and result.num_rows < limit,
            "columns": result.column_names,
            "limit": limit,
            "returned": result.num_rows,
            "expected": len(expected),
            "extra": len(found - expected),
            "missing": len(expected - found),
        }
    }


# --- P7: SHOULD across columns and boost ------------------------------------


def probe_boost(db: Any) -> dict[str, Any]:
    table = make_table(
        db,
        "boost",
        [
            row(
                "A", title="zebra filler", description="filler two", body="filler three"
            ),
            row("B", title="filler one", description="filler two", body="zebra filler"),
            row(
                "C", title="filler one", description="zebra filler", body="filler three"
            ),
            row("D", title="filler one", description="filler two", body="filler three"),
        ],
    )

    def ranked(title: float, description: float, body: float) -> list[str]:
        query = BooleanQuery(
            [
                (Occur.SHOULD, MatchQuery("zebra", "title_icu", boost=title)),
                (
                    Occur.SHOULD,
                    MatchQuery("zebra", "description_icu", boost=description),
                ),
                (Occur.SHOULD, MatchQuery("zebra", "body_icu", boost=body)),
            ]
        )
        result = (
            table.search(query, query_type="fts")
            .where(LIVE, prefilter=True)
            .select(["uid"])
            .limit(10)
            .to_arrow()
        )
        return result.column("uid").to_pylist()

    default = ranked(3.0, 2.0, 1.0)
    reversed_ = ranked(1.0, 2.0, 3.0)
    passed = (
        set(default) == {"A", "B", "C"}
        and set(reversed_) == {"A", "B", "C"}
        and default.index("A") < default.index("B")
        and reversed_.index("B") < reversed_.index("A")
    )
    return {
        "P7": {"pass": passed, "order_default": default, "order_reversed": reversed_}
    }


# --- P8: rows written after the index, before maintenance -------------------


def probe_unindexed(db: Any) -> dict[str, Any]:
    base = [
        row(f"b{i:03d}", title=f"base title {i}", body=f"base row {i}")
        for i in range(50)
    ]
    base.append(row("u0", title="\u53e4\u3044\u984c\u540d", body="old mango text"))
    base.append(row("t0", title="\u6d88\u3048\u308b\u984c", body="doomed lychee"))
    table = make_table(db, "unindexed", base)
    changes = [
        row("n1", title="\u65b0\u3057\u3044\u984c", body="fresh kiwi"),
        row("u0", title="\u65b0\u3057\u3044\u540d\u524d", body="new papaya text"),
        row("t0", title="", body="", deleted=True),
    ]
    (
        table.merge_insert("uid")
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute(pa.Table.from_pylist(changes, schema=SCHEMA))
    )
    unindexed = {
        index.name: table.index_stats(index.name).num_unindexed_rows
        for index in table.list_indices()
    }

    checks: list[dict[str, Any]] = []

    def check(
        name: str, query: Any, expected: set[str], where: str | None = LIVE
    ) -> None:
        result = run_fts(table, query, where=where)
        found = uids(result)
        checks.append(
            {
                "check": name,
                "expected": sorted(expected),
                "found": sorted(found),
                "has_score": "_score" in result.column_names,
                "pass": found == expected and "_score" in result.column_names,
            }
        )

    check("icu word in an added row", MatchQuery("kiwi", "body_icu"), {"n1"})
    check("icu word after an update", MatchQuery("papaya", "body_icu"), {"u0"})
    check("icu word before an update", MatchQuery("mango", "body_icu"), set())
    check("icu word of a tombstone", MatchQuery("lychee", "body_icu"), set())
    check(
        "icu word of a tombstone, no filter",
        MatchQuery("lychee", "body_icu"),
        set(),
        where=None,
    )
    check("phrase in an added row", PhraseQuery("fresh kiwi", "body_icu"), {"n1"})
    check("phrase before an update", PhraseQuery("old mango", "body_icu"), set())
    check(
        "bigram MUST, added and updated",
        ngram_query("\u65b0\u3057\u3044"),
        {"n1", "u0"},
    )
    check("bigram MUST before an update", ngram_query("\u53e4\u3044"), set())
    check("bigram MUST of a tombstone", ngram_query("\u6d88\u3048\u308b"), set())
    verified = all(count > 0 for count in unindexed.values())
    return {
        "P8": {
            "pass": all(c["pass"] for c in checks) and verified,
            "unindexed_rows_per_index": unindexed,
            "unindexed_rows_present": verified,
            "checks": checks,
        }
    }


def main() -> None:
    with tempfile.TemporaryDirectory() as work:
        db = lancedb.connect(work)
        results: dict[str, Any] = {}
        results.update(probe_icu(db))
        results.update(probe_ngram_japanese(db))
        results.update(probe_bigram_must(db))
        results.update(probe_prefilter(db))
        results.update(probe_boost(db))
        results.update(probe_unindexed(db))
    summary = {key: value["pass"] for key, value in sorted(results.items())}
    write_result("f-fulltext", {"summary": summary, "results": results})
    print(summary, file=sys.stderr)


if __name__ == "__main__":
    main()
