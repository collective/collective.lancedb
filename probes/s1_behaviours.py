"""S1 and S2: version-dependent behaviours of a lancedb and pylance pair.

The checks and their expected results (S1a to S1g, S2) were fixed before
the run; see docs/compat/version-spike.md. Synthetic data
only: 10,000 rows built from a fixed vocabulary with a fixed seed. Planted
words sit in known rows, so every check compares the returned rows with an
expected set (no extra rows, no missing rows).

S1a  array_has_any on a list column
S1b  timestamp literal in a filter
S1c  ICU full-text index on the body, one Japanese word
S1d  n-gram full-text index on the title, one substring
S1e  label-list scalar index shows up in the plan of an array_has_any filter
S1f  pylance maintenance steps: incremental index, merge of index segments,
     compaction; no unindexed rows and the expected rows afterwards
S1g  cleanup with a retention period removes only the older versions
S2   the same table opened from lancedb and pylance: same version, a pylance
     maintenance step is visible to a later lancedb search
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import lance
import lancedb
import pyarrow as pa
from lancedb.index import FTS
from lancedb.index import LabelList
from lancedb.query import MatchQuery

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

SEED = 20261117
ROWS = 10_000
JA = json.loads((Path(__file__).parent / "data" / "ja_words.json").read_text("utf-8"))
ICU_WORD = JA["planted_icu_word"]  # planted in the body of ICU_ROWS rows
ICU_ROWS = 37
NGRAM_WORD = "LanceDB"  # planted in the title of NGRAM_ROWS rows
NGRAM_QUERY = "nceD"
NGRAM_ROWS = 12
GROUP = "group:staff"  # planted in the ACL of GROUP_ROWS rows
GROUP_ROWS = 250

# Vocabulary without any character of the planted words, so neither a split
# of the ICU word nor an n-gram of the query can match an unplanted row.
JA_WORDS = JA["filler_words"]
EN_WORDS = ["alpha", "bravo", "kilo", "mike", "papa", "tango", "whisky", "zulu"]
ROLES = ["Anonymous", "Authenticated", "user:a", "user:b"]


def build_rows() -> tuple[pa.Table, dict[str, set[str]]]:
    rng = random.Random(SEED)
    uids = [f"uid-{i:05d}" for i in range(ROWS)]
    icu = set(rng.sample(uids, ICU_ROWS))
    ngram = set(rng.sample(uids, NGRAM_ROWS))
    group = set(rng.sample(uids, GROUP_ROWS))
    base = datetime(2026, 1, 1, tzinfo=UTC)
    titles, bodies, acls, effective = [], [], [], []
    for uid in uids:
        words = [rng.choice(EN_WORDS) for _ in range(3)]
        if uid in ngram:
            words.insert(1, NGRAM_WORD)
        titles.append(" ".join(words))
        body = "".join(rng.choice(JA_WORDS) for _ in range(8))
        if uid in icu:
            body += ICU_WORD + JA["joiner"] + rng.choice(JA_WORDS)
        bodies.append(body)
        acl = rng.sample(ROLES, 2)
        if uid in group:
            acl.append(GROUP)
        acls.append(acl)
        effective.append(base + timedelta(days=rng.randrange(0, 365)))
    table = pa.table(
        {
            "uid": uids,
            "title": titles,
            "body": bodies,
            "allowed_roles_and_users": pa.array(acls, type=pa.list_(pa.string())),
            "effective": pa.array(effective, type=pa.timestamp("us", tz="UTC")),
            "generation": [f"{i:016x}" for i in range(ROWS)],
        }
    )
    cutoff = base + timedelta(days=100)
    expected = {
        "icu": icu,
        "ngram": ngram,
        "group": group,
        "effective_before": {
            u for u, e in zip(uids, effective, strict=True) if e <= cutoff
        },
    }
    # Data-side guarantee of the pre-registration: unplanted rows hold no
    # fragment of the planted words.
    for uid, title, body in zip(uids, titles, bodies, strict=True):
        if uid not in icu:
            assert not any(f in body for f in JA["planted_icu_fragments"])
        if uid not in ngram:
            lowered = title.lower()
            assert not any(
                NGRAM_QUERY.lower()[i : i + 3] in lowered
                for i in range(len(NGRAM_QUERY) - 2)
            )
    return table, expected


def uids_of(result: Any) -> set[str]:
    return set(result.to_arrow().column("uid").to_pylist())


def check(name: str, results: dict[str, Any], fn: Callable[[], dict[str, Any]]) -> None:
    start = time.monotonic()
    try:
        outcome = fn()
    except Exception as exc:  # recorded, not raised
        outcome = {"pass": False, "error": f"{type(exc).__name__}: {exc}"}
    outcome["seconds"] = round(time.monotonic() - start, 3)
    results[name] = outcome
    print(name, "PASS" if outcome.get("pass") else "FAIL", file=sys.stderr)


def compare(got: set[str], expected: set[str]) -> dict[str, Any]:
    return {
        "pass": got == expected,
        "returned": len(got),
        "expected": len(expected),
        "missing": len(expected - got),
        "extra": len(got - expected),
    }


def run(directory: Path) -> dict[str, Any]:
    data, expected = build_rows()
    db = lancedb.connect(str(directory))
    table = db.create_table("documents", data)
    results: dict[str, Any] = {}
    limit = ROWS + 1

    check(
        "S1a",
        results,
        lambda: compare(
            uids_of(
                table.search()
                .where(f"array_has_any(allowed_roles_and_users, ['{GROUP}'])")
                .limit(limit)
            ),
            expected["group"],
        ),
    )
    check(
        "S1b",
        results,
        lambda: compare(
            uids_of(
                table.search()
                .where("effective <= timestamp '2026-04-11T00:00:00+00:00'")
                .limit(limit)
            ),
            expected["effective_before"],
        ),
    )

    def s1c() -> dict[str, Any]:
        table.create_index(
            "body",
            config=FTS(
                base_tokenizer="icu",
                with_position=True,
                stem=False,
                remove_stop_words=False,
                max_token_length=255,
            ),
        )
        got = uids_of(
            table.search(MatchQuery(ICU_WORD, "body"), query_type="fts").limit(limit)
        )
        inside = uids_of(
            table.search(
                MatchQuery(JA["part_of_planted_word"], "body"), query_type="fts"
            ).limit(limit)
        )
        return {**compare(got, expected["icu"]), "part_of_a_word_matches": len(inside)}

    check("S1c", results, s1c)

    def s1d() -> dict[str, Any]:
        table.create_index(
            "title",
            config=FTS(
                base_tokenizer="ngram",
                ngram_min_length=3,
                ngram_max_length=3,
                with_position=True,
                stem=False,
                remove_stop_words=False,
            ),
        )
        got = uids_of(
            table.search(MatchQuery(NGRAM_QUERY, "title"), query_type="fts").limit(
                limit
            )
        )
        return compare(got, expected["ngram"])

    check("S1d", results, s1d)

    def s1e() -> dict[str, Any]:
        table.create_index("allowed_roles_and_users", config=LabelList())
        plan = str(
            table.search()
            .where(
                f"array_has_any(allowed_roles_and_users, ['{GROUP}'])", prefilter=True
            )
            .limit(10)
            .explain_plan(True)
        )
        used = "LabelList" in plan and "ScalarIndexQuery" in plan
        return {
            "pass": used,
            "plan_mentions_label_list": "LabelList" in plan,
            "plan_mentions_scalar_index_query": "ScalarIndexQuery" in plan,
        }

    check("S1e", results, s1e)

    # S1f writes two batches of copies of existing rows under new uids:
    # batch 1 copies rows 0-999, batch 2 copies rows 1000-1499.
    batches = [("new", 0, 1000), ("new2", 1000, 500)]

    def copies_of(planted: set[str]) -> set[str]:
        out = set()
        for prefix, first, count in batches:
            for i in range(count):
                if f"uid-{first + i:05d}" in planted:
                    out.add(f"{prefix}-{i:04d}")
        return out

    def index_shape(ds: Any) -> dict[str, dict[str, int]]:
        shape: dict[str, dict[str, int]] = {}
        for entry in ds.list_indices():
            name = entry["name"]
            item = shape.setdefault(name, {"segments": 0})
            item["segments"] += 1
            item["unindexed"] = ds.stats.index_stats(name)["num_unindexed_rows"]
        return shape

    def s1f() -> dict[str, Any]:
        # The maintenance steps the package calls through pylance, in its
        # order: incremental index (after each write), merge of index
        # segments, compaction. Two writes make two delta segments, so the
        # merge has something to merge.
        shapes = {}
        for prefix, first, count in batches:
            batch = data.slice(first, count)
            batch = batch.set_column(
                0, "uid", pa.array([f"{prefix}-{i:04d}" for i in range(count)])
            )
            (
                table.merge_insert("uid")
                .when_matched_update_all()
                .when_not_matched_insert_all()
                .execute(batch)
            )
            shapes[f"after_write_{prefix}"] = index_shape(lance.dataset(table.uri))
            lance.dataset(table.uri).optimize.optimize_indices(num_indices_to_merge=0)
        ds = lance.dataset(table.uri)
        shapes["after_incremental"] = index_shape(ds)
        fragments_before = len(ds.get_fragments())
        for name in sorted(shapes["after_incremental"]):
            lance.dataset(table.uri).optimize.optimize_indices(
                num_indices_to_merge=2, index_names=[name]
            )
        shapes["after_merge"] = index_shape(lance.dataset(table.uri))
        metrics = lance.dataset(table.uri).optimize.compact_files(
            defer_index_remap=False
        )
        ds = lance.dataset(table.uri)
        shapes["after_compaction"] = index_shape(ds)
        fragments_after = len(ds.get_fragments())
        table.checkout_latest()
        searches = {
            "icu": compare(
                uids_of(
                    table.search(MatchQuery(ICU_WORD, "body"), query_type="fts").limit(
                        limit
                    )
                ),
                expected["icu"] | copies_of(expected["icu"]),
            ),
            "ngram": compare(
                uids_of(
                    table.search(
                        MatchQuery(NGRAM_QUERY, "title"), query_type="fts"
                    ).limit(limit)
                ),
                expected["ngram"] | copies_of(expected["ngram"]),
            ),
            "acl": compare(
                uids_of(
                    table.search()
                    .where(f"array_has_any(allowed_roles_and_users, ['{GROUP}'])")
                    .limit(limit)
                ),
                expected["group"] | copies_of(expected["group"]),
            ),
        }
        incremental = shapes["after_incremental"]
        merged = shapes["after_merge"]
        written = shapes["after_write_new"]
        checks = {
            "rows_were_unindexed_after_a_write": all(
                v["unindexed"] > 0 for v in written.values()
            ),
            "incremental_leaves_no_unindexed_rows": all(
                v["unindexed"] == 0 for v in incremental.values()
            ),
            "merge_reduced_segments": all(
                merged[n]["segments"] < incremental[n]["segments"] for n in incremental
            ),
            "compaction_rewrote_fragments": metrics.fragments_removed > 0
            and fragments_after < fragments_before,
            "no_unindexed_rows_at_the_end": all(
                v["unindexed"] == 0 for v in shapes["after_compaction"].values()
            ),
            "searches_return_the_expected_rows": all(
                r["pass"] for r in searches.values()
            ),
        }
        return {
            "pass": all(checks.values()),
            "checks": checks,
            "index_shapes": shapes,
            "fragments_before_compaction": fragments_before,
            "fragments_after_compaction": fragments_after,
            "compaction": {
                "fragments_removed": metrics.fragments_removed,
                "fragments_added": metrics.fragments_added,
            },
            "searches": searches,
        }

    check("S1f", results, s1f)

    def s2() -> dict[str, Any]:
        # S1f inserted copies of existing rows under new uids, so the copies
        # of planted rows hold the planted word as well.
        expected_now = expected["icu"] | copies_of(expected["icu"])
        ds = lance.dataset(table.uri)
        lance_version = ds.version
        table.checkout_latest()
        lancedb_version = table.version
        got = uids_of(
            table.search(MatchQuery(ICU_WORD, "body"), query_type="fts").limit(limit)
        )
        return {
            **compare(got, expected_now),
            "pass": got == expected_now and lance_version == lancedb_version,
            "lance_version": lance_version,
            "lancedb_version": lancedb_version,
        }

    check("S2", results, s2)

    def s1g() -> dict[str, Any]:
        for i in range(3):
            table.add(data.slice(i, 1).set_column(0, "uid", pa.array([f"old-{i}"])))
        old = {v["version"] for v in lance.dataset(table.uri).versions()}
        time.sleep(10)
        for i in range(2):
            table.add(data.slice(i, 1).set_column(0, "uid", pa.array([f"recent-{i}"])))
        ds = lance.dataset(table.uri)
        all_before = {v["version"] for v in ds.versions()}
        recent = all_before - old
        latest = max(all_before)
        ds.cleanup_old_versions(
            older_than=timedelta(seconds=5), delete_unverified=False
        )
        remaining = {v["version"] for v in lance.dataset(table.uri).versions()}
        ok = remaining == recent and latest in remaining
        return {
            "pass": ok,
            "versions_before": len(all_before),
            "old": len(old),
            "recent": len(recent),
            "remaining": len(remaining),
        }

    check("S1g", results, s1g)
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="s1-s2", help="name of the result file")
    args = parser.parse_args()
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        results = run(Path(tmp))
    elapsed = round(time.monotonic() - start, 1)
    s1 = [k for k in results if k.startswith("S1")]
    summary = {
        "S1_pass": all(results[k].get("pass") for k in s1),
        "S2_pass": bool(results["S2"].get("pass")),
        "budget_seconds": 600,
        "elapsed_seconds": elapsed,
        "outcome": "completed" if elapsed <= 600 else "over budget",
    }
    write_result(
        args.name, {"seed": SEED, "rows": ROWS, "checks": results, "summary": summary}
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
