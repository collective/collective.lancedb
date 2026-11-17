"""S1 and S2: version-dependent behaviours of a lancedb and pylance pair.

Pre-registered in the version spike spec (S1a to S1g, S2). Synthetic data
only: 10,000 rows built from a fixed vocabulary with a fixed seed. Planted
words sit in known rows, so every check compares the returned rows with an
expected set (no extra rows, no missing rows).

S1a  array_has_any on a list column
S1b  timestamp literal in a filter
S1c  ICU full-text index on the body, one Japanese word
S1d  n-gram full-text index on the title, one substring
S1e  label-list scalar index shows up in the plan of an array_has_any filter
S1f  incremental index update through pylance leaves no unindexed rows
S1g  cleanup with a retention period removes only the older versions
S2   the same table opened from lancedb and pylance: same version, a pylance
     maintenance step is visible to a later lancedb search
"""

from __future__ import annotations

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

    def s1f() -> dict[str, Any]:
        more = data.slice(0, 1000)
        more = more.set_column(
            0, "uid", pa.array([f"new-{i:04d}" for i in range(1000)])
        )
        (
            table.merge_insert("uid")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(more)
        )
        ds = lance.dataset(table.uri)
        before = {
            i["name"]: ds.stats.index_stats(i["name"])["num_unindexed_rows"]
            for i in ds.list_indices()
        }
        ds.optimize.optimize_indices(num_indices_to_merge=0)
        ds = lance.dataset(table.uri)
        after = {
            i["name"]: ds.stats.index_stats(i["name"])["num_unindexed_rows"]
            for i in ds.list_indices()
        }
        return {
            "pass": all(v == 0 for v in after.values()) and any(before.values()),
            "unindexed_before": before,
            "unindexed_after": after,
        }

    check("S1f", results, s1f)

    def s2() -> dict[str, Any]:
        # S1f inserted copies of the first 1,000 rows under new uids, so the
        # copies of planted rows hold the planted word as well.
        copies = {
            f"new-{i:04d}" for i in range(1000) if f"uid-{i:05d}" in expected["icu"]
        }
        expected_now = expected["icu"] | copies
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
        "s1-s2", {"seed": SEED, "rows": ROWS, "checks": results, "summary": summary}
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
