"""Probe B: one LanceDB connection and table handles shared by the threads of a
process (the shape the package plans to use), checked before it is built.

The shape (p): one connection, and per table one write handle and one read
handle held in module variables. The read handle stays at the version it
opened; "swapping" opens a new handle from the same connection and replaces
the variable. A search takes the reference once and reads only that handle.

Items B1 to B7 and their pass criteria were fixed before the run (see
docs/compat/shared-backend.md). Each item runs in its own process on a fresh copy of one
synthetic data set:

    b_shared_backend.py build <work>          # data set, indexes, expected sets
    b_shared_backend.py item <name> <work>    # one item; prints a JSON line
    b_shared_backend.py summarize <work>      # writes the raw results

Data: 100,000 synthetic rows, fixed seed. Bodies mix Japanese and English
(1,500 to 2,500 characters). 40 queries (20 on the body with the ICU
tokenizer, 20 on the title with 3-grams), each with an ACL token and a date
prefilter; every expected set has 1 to 40 rows, so a limit of 50 never cuts
it and results are compared as sets.
"""

from __future__ import annotations

import gc
import json
import multiprocessing
import os
import random
import re
import resource
import shutil
import subprocess
import sys
import threading
import time
import traceback
import weakref
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

SEED = 20261118
#: 100,000 in the recorded run; smaller only to try the probe out.
ROWS = int(os.environ.get("B_ROWS", "100000"))
NAME = "documents"
SITE = "/plone"
TOKENS = [f"token:{n:02d}" for n in range(20)]
NOW = datetime(2026, 11, 1, tzinfo=UTC)
NOW_LITERAL = "timestamp '2026-11-01T00:00:00.000000+00:00'"
BODY_QUERIES = 20
TITLE_QUERIES = 20
QUERIES = BODY_QUERIES + TITLE_QUERIES
LIMIT = 50
EN_WORDS = [
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliett", "lima", "mike", "november", "oscar", "papa", "quebec",
    "romeo", "sierra", "tango", "uniform", "victor", "whiskey", "yankee",
]  # fmt: skip
WRITER_ROUNDS = 200
WRITER_ROWS = 50
ITEM_BUDGET = 15 * 60
#: Cache limits of the connection for the B3 rerun ("i-cache").
CACHE_LIMITS = {
    "index_cache_size_bytes": 128 * 2**20,
    "metadata_cache_size_bytes": 64 * 2**20,
}


def body_word(q: int) -> str:
    return f"zqb{q:02d}vx"


def title_word(q: int) -> str:
    # Built so that no 3-gram is shared with another query word or a filler
    # title (filler titles have no digits).
    return f"k{q:02d}v{q:02d}k"


def trigrams(text: str) -> set[str]:
    lowered = text.lower()
    return {lowered[i : i + 3] for i in range(len(lowered) - 2)}


# -- the shared state (shape p) -------------------------------------------------


class Shared:
    """Module-level connection and handles. Nothing opens at import."""

    def __init__(self) -> None:
        self.conn: Any = None
        self.write: Any = None
        self.read: Any = None
        self.pid: int | None = None
        self.path: Path | None = None
        self.swap_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.read_handles: weakref.WeakSet[Any] = weakref.WeakSet()
        self.swap_seconds: list[float] = []

    def open(self, path: Path, cache_limits: dict[str, int] | None = None) -> None:
        import lancedb

        if self.pid is not None and self.pid != os.getpid():
            # After a fork: drop the parent's references without closing them;
            # closing them in the child could hang on runtime state the fork
            # did not copy.
            self.conn = self.write = self.read = None
        if self.conn is None:
            if cache_limits:
                session = lancedb.Session(**cache_limits)
                self.conn = lancedb.connect(str(path), session=session)
            else:
                self.conn = lancedb.connect(str(path))
            self.write = self.conn.open_table(NAME)
            self.read = self.conn.open_table(NAME)
            self.read_handles.add(self.read)
            self.pid = os.getpid()
            self.path = path

    #: Form (q): advance the shared read handle in place instead of swapping.
    advance_in_place = False

    def swap(self) -> float:
        started = time.perf_counter()
        if self.advance_in_place:
            self.read.checkout_latest()
            seconds = time.perf_counter() - started
            with self.swap_lock:
                self.swap_seconds.append(seconds)
            return seconds
        handle = self.conn.open_table(NAME)
        seconds = time.perf_counter() - started
        with self.swap_lock:
            self.read = handle
            self.read_handles.add(handle)
            self.swap_seconds.append(seconds)
        return seconds


class ForkedProcess(RuntimeError):
    """The backend was opened before this process was forked: LanceDB's
    runtime does not survive a fork, so the child must not use it."""


def get_backend() -> Shared:
    """The design chosen after B4 (a): a forked child does not reopen."""
    if SHARED.pid is not None and SHARED.pid != os.getpid():
        raise ForkedProcess("the backend was opened before a fork")
    return SHARED


SHARED = Shared()


# -- data -------------------------------------------------------------------------


def _schema() -> Any:
    import pyarrow as pa

    ts = pa.timestamp("us", tz="UTC")
    return pa.schema(
        [
            pa.field("site_id", pa.string(), nullable=False),
            pa.field("uid", pa.string(), nullable=False),
            pa.field("generation", pa.string(), nullable=False),
            pa.field("title", pa.string(), nullable=False),
            pa.field("description", pa.string(), nullable=True),
            pa.field("body", pa.string(), nullable=False),
            pa.field("allowed_roles_and_users", pa.list_(pa.string()), nullable=False),
            pa.field("effective", ts, nullable=True),
            pa.field("expires", ts, nullable=True),
            pa.field("is_deleted", pa.bool_(), nullable=False),
            pa.field("indexed_at", ts, nullable=False),
        ]
    )


def _ja_words() -> list[str]:
    data = json.loads(
        (Path(__file__).parent / "data" / "ja_words.json").read_text("utf-8")
    )
    words: list[str] = data["filler_words"]
    return words


def filler_body(rng: random.Random, ja: list[str]) -> str:
    target = rng.randint(1500, 2500)
    parts: list[str] = []
    length = 0
    while length < target:
        word = rng.choice(ja) if rng.random() < 0.5 else rng.choice(EN_WORDS)
        parts.append(word)
        length += len(word) + 1
    return " ".join(parts)[:target]


def filler_rows(prefix: str, count: int, rng: random.Random) -> Any:
    """Rows that match no query (no planted word)."""
    import pyarrow as pa

    ja = _ja_words()
    now = datetime.now(tz=UTC)
    rows = [
        {
            "site_id": SITE,
            "uid": f"{prefix}-{n:06d}",
            "generation": "0" * 15 + "1",
            "title": " ".join(rng.choice(EN_WORDS) for _ in range(3)),
            "description": None,
            "body": filler_body(rng, ja),
            "allowed_roles_and_users": rng.sample(TOKENS, rng.randint(1, 4)),
            "effective": None,
            "expires": None,
            "is_deleted": False,
            "indexed_at": now,
        }
        for n in range(count)
    ]
    return pa.Table.from_pylist(rows, schema=_schema())


def query_filter(q: int) -> str:
    token = TOKENS[q % len(TOKENS)]
    return (
        f"site_id = '{SITE}' AND is_deleted = false"
        f" AND array_has_any(allowed_roles_and_users, ['{token}'])"
        f" AND (effective IS NULL OR effective <= {NOW_LITERAL})"
        f" AND (expires IS NULL OR expires > {NOW_LITERAL})"
    )


def build(work: Path) -> dict[str, Any]:
    import lancedb
    import pyarrow as pa
    from lancedb.index import FTS
    from lancedb.index import BTree
    from lancedb.index import LabelList

    started = time.monotonic()
    rng = random.Random(SEED)
    ja = _ja_words()
    uids = [f"uid-{n:06d}" for n in range(ROWS)]
    planted: list[list[int]] = []
    taken: set[int] = set()
    for _q in range(QUERIES):
        count = rng.randint(10, 40)
        rows = []
        while len(rows) < count:
            row = rng.randrange(ROWS)
            if row not in taken:
                taken.add(row)
                rows.append(row)
        planted.append(rows)
    body_plant = {row: q for q in range(BODY_QUERIES) for row in planted[q]}
    title_plant = {row: q for q in range(BODY_QUERIES, QUERIES) for row in planted[q]}
    # Every query keeps its first three planted rows inside its own filter.
    forced = {row: q for q in range(QUERIES) for row in planted[q][:3]}
    templates = [filler_body(rng, ja) for _ in range(3000)]
    columns: dict[str, list[Any]] = {name: [] for name in _schema().names}
    now = datetime.now(tz=UTC)
    for n, uid in enumerate(uids):
        title = " ".join(rng.choice(EN_WORDS) for _ in range(3))
        body = rng.choice(templates)
        if n in body_plant:
            cut = rng.randrange(len(body) // 2)
            body = f"{body[:cut]} {body_word(body_plant[n])} {body[cut:]}"[:2500]
        if n in title_plant:
            title = f"{title} {title_word(title_plant[n])}"
        acl = rng.sample(TOKENS, rng.randint(1, 4))
        effective = expires = None
        roll = rng.random()
        if roll < 0.05:
            effective = NOW + timedelta(days=rng.randint(1, 300))
        elif roll < 0.10:
            expires = NOW - timedelta(days=rng.randint(1, 300))
        elif roll < 0.15:
            effective = NOW - timedelta(days=rng.randint(1, 300))
            expires = NOW + timedelta(days=rng.randint(1, 300))
        if n in forced:
            token = TOKENS[forced[n] % len(TOKENS)]
            if token not in acl:
                acl.append(token)
            effective = expires = None
        for name, value in (
            ("site_id", SITE),
            ("uid", uid),
            ("generation", "0" * 15 + "1"),
            ("title", title),
            ("description", None),
            ("body", body),
            ("allowed_roles_and_users", acl),
            ("effective", effective),
            ("expires", expires),
            ("is_deleted", False),
            ("indexed_at", now),
        ):
            columns[name].append(value)
    data = pa.Table.from_pydict(columns, schema=_schema())

    def active(n: int) -> bool:
        effective, expires = columns["effective"][n], columns["expires"][n]
        return (effective is None or effective <= NOW) and (
            expires is None or expires > NOW
        )

    expected: list[list[str]] = []
    for q in range(QUERIES):
        token = TOKENS[q % len(TOKENS)]
        expected.append(
            sorted(
                uids[n]
                for n in planted[q]
                if token in columns["allowed_roles_and_users"][n] and active(n)
            )
        )
        assert 1 <= len(expected[q]) <= 40, (q, len(expected[q]))
    # The planted words occur in the planted rows only.
    for q in range(BODY_QUERIES):
        word = body_word(q)
        found = {n for n, body in enumerate(columns["body"]) if word in body}
        assert found == set(planted[q]), q
    title_grams = {q: trigrams(title_word(q)) for q in range(BODY_QUERIES, QUERIES)}
    for n, title in enumerate(columns["title"]):
        grams = trigrams(title)
        for q, wanted in title_grams.items():
            if grams & wanted:
                assert n in planted[q], (q, n)

    base = work / "base"
    db = lancedb.connect(str(base))
    table = db.create_table(NAME, data)
    table.create_index("uid", config=BTree())
    table.create_index("allowed_roles_and_users", config=LabelList())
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
    (work / "expected.json").write_text(json.dumps(expected))
    size = sum(f.stat().st_size for f in base.rglob("*") if f.is_file())
    return {
        "rows": ROWS,
        "queries": QUERIES,
        "expected_sizes": [len(e) for e in expected],
        "bytes_on_disk": size,
        "seconds": round(time.monotonic() - started, 1),
    }


# -- helpers ------------------------------------------------------------------------


def expected_sets(work: Path) -> list[set[str]]:
    return [set(e) for e in json.loads((work / "expected.json").read_text())]


def copy_base(work: Path, label: str) -> Path:
    target = work / f"copy-{label}-{os.getpid()}"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(work / "base", target)
    return target


def search(handle: Any, q: int) -> set[str]:
    from lancedb.query import MatchQuery

    if q < BODY_QUERIES:
        match = MatchQuery(body_word(q), "body")
    else:
        match = MatchQuery(title_word(q), "title")
    result = (
        handle.search(match, query_type="fts")
        .where(query_filter(q), prefilter=True)
        .select(["uid"])
        .limit(LIMIT)
        .to_arrow()
    )
    return set(result.column("uid").to_pylist())


def uids_where(handle: Any, where: str) -> set[str]:
    result = handle.search().where(where).select(["uid"]).limit(None).to_arrow()
    return set(result.column("uid").to_pylist())


def in_clause(uids: set[str]) -> str:
    return "uid IN (" + ", ".join(f"'{u}'" for u in sorted(uids)) + ")"


def rss() -> dict[str, int]:
    values = {}
    for line in Path("/proc/self/status").read_text().splitlines():
        key, _, rest = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            values[key] = int(rest.split()[0]) * 1024
    return values


def settle() -> dict[str, int]:
    gc.collect()
    time.sleep(5)
    return rss()


def write_batch(shared: Shared, prefix: str, rng: random.Random, rows: int) -> int:
    """One merge_insert through the write handle; returns the new version."""
    batch = filler_rows(prefix, rows, rng)
    with shared.write_lock:
        shared.write.checkout_latest()
        result = (
            shared.write.merge_insert("uid")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(batch)
        )
    return int(result.version)


def writer_load(
    shared: Shared,
    rounds: int,
    errors: list[str],
    tag: str,
    after: Callable[[int, str], None] | None = None,
) -> None:
    rng = random.Random(f"{SEED}-{tag}")
    for n in range(rounds):
        try:
            version = write_batch(shared, f"w-{tag}-{n:03d}", rng, WRITER_ROWS)
            shared.swap()
            if after is not None:
                after(version, f"w-{tag}-{n:03d}-000000")
        except Exception as exc:
            errors.append(
                f"writer: {type(exc).__name__}: {without_paths(str(exc))[:200]}"
            )


def run_searchers(
    threads: int,
    per_thread: int,
    body: Callable[[int, int], str | None],
) -> dict[str, Any]:
    """Run ``body(thread, n)`` in threads; it returns an error text or None."""
    errors: list[str] = []
    lock = threading.Lock()

    def worker(t: int) -> None:
        for n in range(per_thread):
            try:
                problem = body(t, n)
            except Exception as exc:
                problem = f"{type(exc).__name__}: {without_paths(str(exc))[:200]}"
            if problem:
                with lock:
                    errors.append(problem)

    pool = [
        threading.Thread(target=worker, args=(t,), daemon=True) for t in range(threads)
    ]
    started = time.monotonic()
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join(max(0.0, ITEM_BUDGET - (time.monotonic() - started)))
    hung = sum(thread.is_alive() for thread in pool)
    return {
        "errors": len(errors),
        "error_samples": errors[:5],
        "hung_threads": hung,
        "seconds": round(time.monotonic() - started, 1),
    }


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, round(0.95 * len(ordered)) - 1)] if ordered else 0.0


# -- items ----------------------------------------------------------------------------


def item_b1(work: Path) -> dict[str, Any]:
    expected = expected_sets(work)
    SHARED.open(copy_base(work, "b1"))
    writer_errors: list[str] = []
    writer = threading.Thread(
        target=writer_load,
        args=(SHARED, WRITER_ROUNDS, writer_errors, "b1"),
        daemon=True,
    )

    def body(t: int, n: int) -> str | None:
        q = (t * 500 + n) % QUERIES
        handle = SHARED.read
        got = search(handle, q)
        return None if got == expected[q] else f"mismatch q={q}"

    writer.start()
    searches = run_searchers(16, 500, body)
    writer.join(ITEM_BUDGET)
    passed = (
        searches["errors"] == 0
        and searches["hung_threads"] == 0
        and not writer_errors
        and not writer.is_alive()
        and searches["seconds"] <= ITEM_BUDGET
    )
    return {
        "pass": passed,
        "searches": 16 * 500,
        **searches,
        "writer_errors": writer_errors[:5],
        "writer_rounds": WRITER_ROUNDS,
        "swaps": len(SHARED.swap_seconds),
    }


def item_b2a(work: Path) -> dict[str, Any]:
    SHARED.open(copy_base(work, "b2a"))
    checks: list[bool] = []
    errors: list[str] = []
    ready: list[str] = []
    turn = threading.Event()
    done = threading.Event()

    def reader() -> None:
        for _ in range(WRITER_ROUNDS):
            turn.wait()
            turn.clear()
            uid = ready.pop()
            try:
                checks.append(bool(uids_where(SHARED.read, f"uid = '{uid}'")))
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {without_paths(str(exc))[:200]}")
                checks.append(False)
            done.set()

    def after(_version: int, uid: str) -> None:
        ready.append(uid)
        turn.set()
        done.wait()
        done.clear()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    writer_load(SHARED, WRITER_ROUNDS, errors, "b2a", after)
    thread.join(60)
    return {
        "visible": sum(checks),
        "checks": len(checks),
        "errors": errors[:5],
        "swap_seconds": SHARED.swap_seconds,
    }


def _b2b_writer(path: str, pipe: Any) -> None:
    import lancedb

    table = lancedb.connect(path).open_table(NAME)
    rng = random.Random(f"{SEED}-b2b")
    for n in range(WRITER_ROUNDS):
        batch = filler_rows(f"w-b2b-{n:03d}", WRITER_ROWS, rng)
        table.checkout_latest()
        result = (
            table.merge_insert("uid")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute(batch)
        )
        pipe.send((int(result.version), f"w-b2b-{n:03d}-000000"))
        pipe.recv()
    pipe.send(None)


def item_b2b(work: Path) -> dict[str, Any]:
    path = copy_base(work, "b2b")
    SHARED.open(path)
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_b2b_writer, args=(str(path), child))
    process.start()
    before = after = versions_match = 0
    errors: list[str] = []
    rounds = 0
    while True:
        message = parent.recv()
        if message is None:
            break
        version, uid = message
        rounds += 1
        try:
            before += bool(uids_where(SHARED.read, f"uid = '{uid}'"))
            SHARED.swap()
            versions_match += int(SHARED.read.version) == version
            after += bool(uids_where(SHARED.read, f"uid = '{uid}'"))
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {without_paths(str(exc))[:200]}")
        parent.send("ok")
    process.join(60)
    return {
        "rounds": rounds,
        "visible_before_swap": before,
        "visible_after_swap": after,
        "version_matches": versions_match,
        "errors": errors[:5],
        "swap_seconds": SHARED.swap_seconds,
    }


def item_b3(work: Path, form: str) -> dict[str, Any]:
    import lancedb

    expected = expected_sets(work)
    path = copy_base(work, f"b3{form}")
    # Path (1) of the pre-registered handling of a B3 failure: the shared
    # form with limits on the connection's caches.
    SHARED.open(path, CACHE_LIMITS if form == "i-cache" else None)
    SHARED.advance_in_place = form == "q"
    retries = {"n": 0}
    search(SHARED.read, 0)
    baseline = settle()
    threads = 4 if form == "iii" else 16
    total = 8000
    counter = {"n": 0}
    lock = threading.Lock()
    mismatches: list[str] = []

    def one_search(q: int) -> set[str]:
        if form == "ii":
            connection = lancedb.connect(str(path))
            return search(connection.open_table(NAME), q)
        if form == "q":
            # The version may move during the search: compare before and
            # after, and run it again once if it moved.
            handle = SHARED.read
            for _attempt in range(2):
                before = int(handle.version)
                got = search(handle, q)
                if int(handle.version) == before:
                    return got
                with lock:
                    retries["n"] += 1
            return got
        return search(SHARED.read, q)

    def phase(searches: int, rounds: int) -> dict[str, Any]:
        writer_errors: list[str] = []
        writer = threading.Thread(
            target=writer_load,
            args=(SHARED, rounds, writer_errors, f"b3{form}-{counter['n']}"),
            daemon=True,
        )
        per_thread = searches // threads

        def body(t: int, n: int) -> str | None:
            with lock:
                counter["n"] += 1
                q = counter["n"] % QUERIES
            got = one_search(q)
            if got != expected[q]:
                mismatches.append(f"q={q}")
                return f"mismatch q={q}"
            return None

        writer.start()
        outcome = run_searchers(threads, per_thread, body)
        writer.join(ITEM_BUDGET)
        outcome["writer_errors"] = writer_errors[:3]
        return outcome

    first = phase(2000, WRITER_ROUNDS // 4)
    at_2000 = settle()
    second = phase(total - 2000, WRITER_ROUNDS - WRITER_ROUNDS // 4)
    end = settle()
    gc.collect()
    live_handles = len(SHARED.read_handles)
    return {
        "form": form,
        "cache_limits": CACHE_LIMITS if form == "i-cache" else None,
        "version_retries": retries["n"],
        "threads": threads,
        "searches": counter["n"],
        "baseline": baseline,
        "after_2000": at_2000,
        "end": end,
        "increase": end["VmRSS"] - baseline["VmRSS"],
        "growth_2000_to_end": end["VmRSS"] - at_2000["VmRSS"],
        "live_read_handles": live_handles,
        "errors": first["errors"] + second["errors"],
        "error_samples": (first["error_samples"] + second["error_samples"])[:5],
        "writer_errors": first["writer_errors"] + second["writer_errors"],
        "hung_threads": first["hung_threads"] + second["hung_threads"],
        "seconds": first["seconds"] + second["seconds"],
        "malloc_env": sorted(k for k in os.environ if k.startswith("MALLOC_")),
    }


def item_b4(work: Path) -> dict[str, Any]:
    expected = expected_sets(work)
    path = copy_base(work, "b4")
    # (b) importing the module opens nothing.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'probes'); import b_shared_backend as m; "
            "print(m.SHARED.conn is None and m.SHARED.read is None)",
        ],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    import_opens_nothing = probe.stdout.strip() == "True"
    # (a) fork after the parent opened and searched.
    SHARED.open(path)
    search(SHARED.read, 0)
    parent_handle_id = id(SHARED.read)
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(reader)
        code = 1
        try:
            SHARED.open(path)
            fresh = id(SHARED.read) != parent_handle_id
            good = sum(
                search(SHARED.read, n % QUERIES) == expected[n % QUERIES]
                for n in range(100)
            )
            os.write(writer, json.dumps({"good": good, "fresh_handle": fresh}).encode())
            code = 0
        except BaseException as exc:
            os.write(writer, json.dumps({"error": type(exc).__name__}).encode())
        finally:
            os._exit(code)
    os.close(writer)
    started = time.monotonic()
    parent_good = sum(
        search(SHARED.read, n % QUERIES) == expected[n % QUERIES] for n in range(100)
    )
    finished = False
    while time.monotonic() - started < 60:
        done, _status = os.waitpid(pid, os.WNOHANG)
        if done:
            finished = True
            break
        time.sleep(0.1)
    child_seconds = round(time.monotonic() - started, 1)
    timed_out = not finished
    if timed_out:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    child = json.loads(os.read(reader, 4096) or b"{}")
    return {
        "pass": (
            import_opens_nothing
            and not timed_out
            and child.get("good") == 100
            and child.get("fresh_handle") is True
            and parent_good == 100
        ),
        "import_opens_nothing": import_opens_nothing,
        "child": child,
        "child_finished_within_60s": not timed_out,
        "child_seconds": child_seconds,
        "parent_good": parent_good,
    }


def item_b4_prime(work: Path) -> dict[str, Any]:
    """B4 (a'), fixed before the recorded run: after a fork, the child gets
    an error from get_backend instead of reopening."""
    expected = expected_sets(work)
    SHARED.open(copy_base(work, "b4p"))
    search(SHARED.read, 0)
    forks = []
    for _ in range(10):
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(reader)
            refused = 0
            for _call in range(100):
                try:
                    get_backend()
                except ForkedProcess:
                    refused += 1
            os.write(writer, json.dumps({"refused": refused}).encode())
            os._exit(0)
        os.close(writer)
        started = time.monotonic()
        parent_good = sum(
            search(get_backend().read, n % QUERIES) == expected[n % QUERIES]
            for n in range(100)
        )
        finished = False
        while time.monotonic() - started < 60:
            done, _status = os.waitpid(pid, os.WNOHANG)
            if done:
                finished = True
                break
            time.sleep(0.05)
        if not finished:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
        child = json.loads(os.read(reader, 4096) or b"{}")
        os.close(reader)
        forks.append(
            {
                "refused": child.get("refused"),
                "finished_within_60s": finished,
                "seconds": round(time.monotonic() - started, 2),
                "parent_good": parent_good,
            }
        )
    return {
        "pass": all(
            f["refused"] == 100 and f["finished_within_60s"] and f["parent_good"] == 100
            for f in forks
        ),
        "forks": forks,
    }


def _maintain(path: str) -> None:
    import lance

    lance.dataset(path).optimize.optimize_indices(num_indices_to_merge=0)
    lance.dataset(path).optimize.compact_files(defer_index_remap=False)
    lance.dataset(path).cleanup_old_versions(older_than=timedelta(seconds=3600))


def _unindexed(handle: Any) -> int:
    return max(
        (
            int(handle.index_stats(config.name).num_unindexed_rows)
            for config in handle.list_indices()
        ),
        default=0,
    )


def item_b5(work: Path, mode: str) -> dict[str, Any]:
    import lance

    expected = expected_sets(work)
    path = copy_base(work, f"b5{mode}")
    SHARED.open(path)
    table_path = str(path / f"{NAME}.lance")

    def timed_searches() -> tuple[int, float]:
        started = time.monotonic()
        handle = SHARED.read
        good = sum(search(handle, q) == expected[q] for q in range(QUERIES))
        return good, round(time.monotonic() - started, 3)

    good_before, seconds_before = timed_searches()
    write_batch(SHARED, "w-b5", random.Random(f"{SEED}-b5"), 5000)
    SHARED.swap()
    unindexed_written = _unindexed(SHARED.read)
    if mode == "a":
        _maintain(table_path)
    else:
        context = multiprocessing.get_context("spawn")
        process = context.Process(target=_maintain, args=(table_path,))
        process.start()
        process.join(ITEM_BUDGET)
    SHARED.swap()
    latest = int(lance.dataset(table_path).version)
    good_after, seconds_after = timed_searches()
    return {
        "mode": mode,
        "pass": (
            int(SHARED.read.version) == latest
            and _unindexed(SHARED.read) == 0
            and good_after == QUERIES
        ),
        "unindexed_after_write": unindexed_written,
        "read_version": int(SHARED.read.version),
        "dataset_version": latest,
        "unindexed_after": _unindexed(SHARED.read),
        "good_before": good_before,
        "good_after": good_after,
        "search_seconds_before": seconds_before,
        "search_seconds_after": seconds_after,
    }


VANISH_MARKERS = (
    "no such file or directory",
    "not found",
    "stale file handle",
    "os error 2)",
    "os error 116)",
)


_PATH = re.compile(r"/[^\s,]+")


def without_paths(text: str) -> str:
    """Error text with file paths replaced: raw results hold no paths."""
    return _PATH.sub("<path>", text)


def _files(table_path: Path) -> set[str]:
    return {
        str(f.relative_to(table_path)) for f in table_path.rglob("*") if f.is_file()
    }


def _b6_mutate(path: str, uids: list[str], pinned: int) -> dict[str, Any]:
    import lance
    import lancedb
    import pyarrow as pa

    table = lancedb.connect(path).open_table(NAME)
    table_path = Path(path) / f"{NAME}.lance"
    rows = table.search().where(in_clause(set(uids))).limit(None).to_arrow()
    rows = rows.select(_schema().names)
    rows = rows.set_column(
        rows.schema.get_field_index("description"),
        pa.field("description", pa.string(), nullable=True),
        pa.array([f"{uid}-{pinned}" for uid in rows.column("uid").to_pylist()]),
    )
    (
        table.merge_insert("uid")
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute(rows)
    )
    lance.dataset(str(table_path)).optimize.compact_files(defer_index_remap=False)
    dataset = lance.dataset(str(table_path))
    dataset.optimize.optimize_indices(num_indices_to_merge=1000)
    at_v = lance.dataset(str(table_path), version=pinned)
    v_files = {
        str(Path(file.path).name)
        for fragment in at_v.get_fragments()
        for file in fragment.data_files()
    }
    before = _files(table_path)
    lance.dataset(str(table_path)).cleanup_old_versions(older_than=timedelta(0))
    after = _files(table_path)
    removed = before - after
    removed_v_data = {name for name in removed if Path(name).name in v_files}
    return {"removed_files": len(removed), "removed_files_of_v": len(removed_v_data)}


def item_b6(work: Path) -> dict[str, Any]:
    import lancedb

    expected = expected_sets(work)
    path = copy_base(work, "b6")
    rng = random.Random(f"{SEED}-b6")
    all_expected = sorted(set().union(*expected))
    filler = [f"uid-{n:06d}" for n in rng.sample(range(ROWS), min(4000, ROWS))]
    rounds = []
    observed = 0
    second_failures = 0
    unrecognized: list[str] = []
    messages: list[str] = []
    context = multiprocessing.get_context("spawn")
    for n in range(20):
        connection = lancedb.connect(str(path))
        pinned = connection.open_table(NAME)
        version = int(pinned.version)
        uids = (all_expected + [u for u in filler if u not in all_expected])[:2000]
        with context.Pool(1) as pool:
            files = pool.apply(_b6_mutate, (str(path), uids, version))
        partial = vanished = retried = 0
        for q in range(QUERIES):
            try:
                got = search(pinned, q)
            except Exception as exc:
                text = str(exc).lower()
                if any(marker in text for marker in VANISH_MARKERS):
                    vanished += 1
                    if len(messages) < 5:
                        messages.append(
                            f"{type(exc).__name__}: " + without_paths(str(exc))[:160]
                        )
                else:
                    unrecognized.append(
                        f"{type(exc).__name__}: {without_paths(str(exc))[:160]}"
                    )
                retried += 1
                try:
                    got = search(connection.open_table(NAME), q)
                except Exception as again:
                    second_failures += 1
                    unrecognized.append(f"second: {type(again).__name__}")
                    continue
            if got != expected[q]:
                partial += 1
        observed += vanished
        rounds.append(
            {
                "round": n,
                "pinned_version": version,
                **files,
                "vanished": vanished,
                "retried": retried,
                "mismatches": partial,
            }
        )
    mismatches = sum(r["mismatches"] for r in rounds)
    if observed == 0:
        verdict = "not confirmed"
    elif mismatches == 0 and second_failures == 0 and not unrecognized:
        verdict = "pass"
    else:
        verdict = "fail"
    return {
        "verdict": verdict,
        "vanish_observed": observed,
        "mismatches": mismatches,
        "second_failures": second_failures,
        "unrecognized_errors": unrecognized[:5],
        "vanish_messages": messages,
        "rounds": rounds,
    }


def item_b7(work: Path) -> dict[str, Any]:
    expected = expected_sets(work)
    SHARED.open(copy_base(work, "b7"))
    writer_errors: list[str] = []
    writer = threading.Thread(
        target=writer_load,
        args=(SHARED, WRITER_ROUNDS, writer_errors, "b7"),
        daemon=True,
    )
    one_version = {"n": 0}
    lock = threading.Lock()

    def body(t: int, n: int) -> str | None:
        qa = (t * 500 + n) % BODY_QUERIES
        qb = BODY_QUERIES + (t * 500 + n) % TITLE_QUERIES
        handle = SHARED.read  # the reference is taken once
        versions = []
        versions.append(int(handle.version))
        first = search(handle, qa)
        versions.append(int(handle.version))
        second = search(handle, qb)
        versions.append(int(handle.version))
        third = uids_where(handle, query_filter(qa) + " AND " + in_clause(expected[qa]))
        versions.append(int(handle.version))
        fourth = uids_where(handle, in_clause(expected[qa]))
        if len(set(versions)) == 1:
            with lock:
                one_version["n"] += 1
        else:
            return f"versions moved {versions}"
        if (first, second, third, fourth) != (
            expected[qa],
            expected[qb],
            expected[qa],
            expected[qa],
        ):
            return f"mismatch qa={qa} qb={qb}"
        return None

    writer.start()
    searches = run_searchers(16, 500, body)
    writer.join(ITEM_BUDGET)
    return {
        "pass": (
            one_version["n"] == 8000
            and searches["errors"] == 0
            and searches["hung_threads"] == 0
            and not writer_errors
        ),
        "searches": 8000,
        "one_version": one_version["n"],
        **searches,
        "writer_errors": writer_errors[:5],
        "retries_used": 0,
    }


ITEMS: dict[str, Callable[[Path], dict[str, Any]]] = {
    "B1": item_b1,
    "B2a": item_b2a,
    "B2b": item_b2b,
    "B3-i": lambda work: item_b3(work, "i"),
    "B3-ii": lambda work: item_b3(work, "ii"),
    "B3-iii": lambda work: item_b3(work, "iii"),
    "B3-i-cache": lambda work: item_b3(work, "i-cache"),
    "B3-q": lambda work: item_b3(work, "q"),
    "B4": item_b4,
    "B4-prime": item_b4_prime,
    "B5a": lambda work: item_b5(work, "a"),
    "B5b": lambda work: item_b5(work, "b"),
    "B6": item_b6,
    "B7": item_b7,
}


def run_item(name: str, work: Path) -> None:
    started = time.monotonic()
    try:
        result = ITEMS[name](work)
    except Exception as exc:
        result = {
            "failure": f"{type(exc).__name__}: {without_paths(str(exc))[:300]}",
            "trace": without_paths(traceback.format_exc())[-1500:],
        }
    result["item"] = name
    result["item_seconds"] = round(time.monotonic() - started, 1)
    result["max_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    results = work / "results"
    results.mkdir(exist_ok=True)
    (results / f"{name}-{len(list(results.glob(name + '-*')))}.json").write_text(
        json.dumps(result)
    )
    print(
        json.dumps(
            {
                k: v
                for k, v in result.items()
                if k not in ("swap_seconds", "rounds", "trace")
            }
        ),
        flush=True,
    )
    for copy in work.glob(f"copy-*-{os.getpid()}"):
        shutil.rmtree(copy, ignore_errors=True)


def summarize(work: Path) -> None:
    from common import write_result

    results: dict[str, list[dict[str, Any]]] = {}
    for file in sorted((work / "results").glob("*.json")):
        data = json.loads(file.read_text())
        results.setdefault(data["item"], []).append(data)
    build_info = json.loads((work / "build.json").read_text())
    verdicts: dict[str, Any] = {}
    b1 = results.get("B1", [{}])[0]
    verdicts["B1"] = "pass" if b1.get("pass") else "fail"
    a = results.get("B2a", [{}])[0]
    b = results.get("B2b", [{}])[0]
    swaps = list(a.get("swap_seconds", [])) + list(b.get("swap_seconds", []))
    swap_p95 = p95(swaps)
    verdicts["B2"] = (
        "pass"
        if a.get("visible") == WRITER_ROUNDS
        and b.get("visible_after_swap") == WRITER_ROUNDS
        and b.get("version_matches") == WRITER_ROUNDS
        and swap_p95 <= 0.2
        else "fail"
    )
    forms = {
        form: results.get(f"B3-{form}", [])
        for form in ("i", "ii", "iii", "i-cache", "q")
    }
    value = {
        form: max((r.get("increase", 0) for r in runs), default=None)
        for form, runs in forms.items()
    }
    shared_runs = forms["i"]
    verdicts["B3"] = (
        "pass"
        if len(shared_runs) == 3
        and len(forms["ii"]) == 3
        and value["i"] is not None
        and value["ii"] is not None
        and value["i"] <= 512 * 2**20
        and all(r.get("growth_2000_to_end", 1 << 62) <= 64 * 2**20 for r in shared_runs)
        and value["i"] <= value["ii"]
        and all(r.get("live_read_handles", 99) <= 2 for r in shared_runs)
        and all(r.get("errors") == 0 for r in shared_runs)
        else "fail"
    )
    verdicts["B4"] = "pass" if results.get("B4", [{}])[0].get("pass") else "fail"
    verdicts["B4-prime"] = (
        "pass" if results.get("B4-prime", [{}])[0].get("pass") else "fail"
    )
    verdicts["B5"] = (
        "pass"
        if all(results.get(name, [{}])[0].get("pass") for name in ("B5a", "B5b"))
        else "fail"
    )
    verdicts["B6"] = results.get("B6", [{}])[0].get("verdict", "fail")
    verdicts["B7"] = "pass" if results.get("B7", [{}])[0].get("pass") else "fail"
    for runs in results.values():
        for run in runs:
            run.pop("swap_seconds", None)
            run.pop("trace", None)
    write_result(
        os.environ.get("SUMMARY_NAME", "shared-backend"),
        {
            "build": build_info,
            "verdicts": verdicts,
            "swap_seconds_p95": round(swap_p95, 4),
            "swaps_counted": len(swaps),
            "b3_values": value,
            "results": results,
        },
    )


def main() -> int:
    command = sys.argv[1]
    work = Path(sys.argv[-1])
    if command == "build":
        work.mkdir(parents=True, exist_ok=True)
        info = build(work)
        (work / "build.json").write_text(json.dumps(info))
        print(json.dumps(info), flush=True)
    elif command == "item":
        run_item(sys.argv[2], work)
    elif command == "summarize":
        summarize(work)
    else:
        raise SystemExit(f"unknown command {command}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
