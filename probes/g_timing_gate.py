"""Probe G: the timing gate of the index path (docs/compat/timing-gate.md).

Builds a Plone site with synthetic content (English and Japanese text,
private documents, folders three deep), lets the worker build the full-text
table on a real LanceDB directory, maintains it once, and times the 30
queries of ``data/timing_queries.json`` as anonymous:

- path (1): ``portal_catalog(SearchableText=q)`` at the site root;
- path (2): ``@lancedb-search`` at the root and on a folder three deep,
  ``b_size=25`` with snippets.

Each query is run once to warm up, then five times; the maximum is the
measure. The budget was fixed before the first run. Run it in the package's
environment (it needs Plone), on one core:

    taskset -c 0 .venv/bin/python probes/g_timing_gate.py [--docs 50000]
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).parent))
from common import write_result

DATA = Path(__file__).parent / "data"
SEED = 20261118
PATH_1_LIMIT = 1.0
PATH_2_LIMIT = 1.5
REPORT_ABOVE = 0.3
RUNS = 5

EN_FILLER = (
    "the",
    "a",
    "of",
    "and",
    "to",
    "in",
    "report",
    "meeting",
    "library",
    "research",
    "project",
    "data",
    "system",
    "table",
    "index",
    "search",
    "query",
    "document",
    "folder",
    "garden",
    "window",
    "mountain",
    "city",
    "summer",
    "winter",
    "morning",
    "evening",
    "market",
    "station",
    "bridge",
    "forest",
    "letter",
    "music",
    "paper",
    "story",
    "history",
    "science",
    "health",
    "travel",
    "coffee",
    "school",
    "village",
)


class CutOff(Exception):
    """The run went past its wall-clock budget."""


def set_up_layer(layer: Any) -> list[Any]:
    """Set up a plone.testing layer and its bases, as a test runner would."""
    order: list[Any] = []

    def visit(item: Any) -> None:
        for base in item.__bases__:
            visit(base)
        if item not in order:
            order.append(item)

    visit(layer)
    for item in order:
        item.setUp()
    for item in order:
        item.testSetUp()
    return order


def text_of(rng: random.Random, language: str, length: int, ja: dict[str, Any]) -> str:
    words: list[str] = []
    size = 0
    while size < length:
        if language == "en":
            word = rng.choice(EN_FILLER)
            words.append(word)
            size += len(word) + 1
        else:
            word = rng.choice(ja["filler_words"])
            words.append(word + ja["joiner"])
            size += len(word) + 1
    return (" " if language == "en" else "").join(words)[:length]


def planted(rng: random.Random, docs: int) -> dict[str, bool]:
    rare = 20 / docs
    harbor = rng.random() < 0.1
    minato = rng.random() < 0.1
    return {
        "quokka": rng.random() < rare,
        "\u937e\u4e73\u6d1e": rng.random() < rare,
        "harbor": harbor,
        "\u6e2f\u753a": minato,
        "river": rng.random() < 0.5,
        "\u5ddd\u6cbf\u3044": rng.random() < 0.5,
        "almanac": rng.random() < 0.01,
        "phrase_en": harbor and rng.random() < 0.2,
        "phrase_ja": minato and rng.random() < 0.2,
    }


def document_text(
    rng: random.Random, n: int, docs: int, ja: dict[str, Any]
) -> tuple[str, str, str, dict[str, bool]]:
    language = "en" if n % 2 == 0 else "ja"
    length = int(min(20_000, max(200, rng.lognormvariate(math.log(2000), 0.5))))
    body = text_of(rng, language, length, ja)
    marks = planted(rng, docs)
    extra = []
    for word in (
        "quokka",
        "\u937e\u4e73\u6d1e",
        "harbor",
        "\u6e2f\u753a",
        "river",
        "\u5ddd\u6cbf\u3044",
    ):
        if marks[word]:
            extra.append(word)
    if marks["phrase_en"]:
        extra.append("harbor river")
    if marks["phrase_ja"]:
        extra.append("\u6e2f\u753a\u306e\u5ddd\u6cbf\u3044")
    position = rng.randint(0, max(0, len(body) - 1))
    body = body[:position] + " " + " ".join(extra) + " " + body[position:]
    title = text_of(rng, language, rng.randint(20, 60), ja)
    if marks["almanac"]:
        title = "almanac " + title
    description = text_of(rng, language, rng.randint(60, 200), ja)
    return title, description, body, marks


def timed(call: Any) -> tuple[list[float], Any]:
    result = call()  # warm up
    times = []
    for _ in range(RUNS):
        start = time.perf_counter()
        result = call()
        times.append(time.perf_counter() - start)
    return times, result


def disk_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def run(docs: int, wall: float, work: Path) -> dict[str, Any]:
    started = time.monotonic()

    def check_wall(stage: str) -> None:
        if time.monotonic() - started > wall:
            raise CutOff(stage)

    import transaction
    from plone.app.testing import SITE_OWNER_NAME
    from plone.app.testing import login
    from plone.app.testing import logout
    from plone.app.textfield.value import RichTextValue
    from plone.testing.zope import Browser

    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.records import MaintenancePolicy
    from collective.lancedb.backend.shared import use_backend
    from collective.lancedb.catalog import build_store
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings
    from collective.lancedb.indexing.plone import PloneSiteSource
    from collective.lancedb.indexing.worker import IndexWorker
    from collective.lancedb.indexing.worker import WorkerSettings
    from collective.lancedb.site import active_table
    from collective.lancedb.testing import FUNCTIONAL_TESTING
    from plone import api

    set_up_layer(FUNCTIONAL_TESTING)
    app = FUNCTIONAL_TESTING["app"]
    portal = FUNCTIONAL_TESTING["portal"]
    db = FUNCTIONAL_TESTING["zodbDB"]
    uri = work / "lancedb"
    settings = Settings(role=Role.WRITER, uri=uri, client_home=work)
    backend = EmbeddedBackend(uri)
    ja = json.loads((DATA / "ja_words.json").read_text(encoding="utf-8"))
    queries = json.loads((DATA / "timing_queries.json").read_text(encoding="utf-8"))
    rng = random.Random(SEED)
    record: dict[str, Any] = {"docs": docs, "seed": SEED, "stages": {}}

    with use_settings(settings), use_backend(backend):
        login(app, SITE_OWNER_NAME)
        api.portal.get_tool("portal_workflow").setChainForPortalTypes(
            ("Document", "Folder"), ("simple_publication_workflow",)
        )
        portal.manage_permission(
            "plone.restapi: Use REST API", ["Anonymous", "Authenticated"], acquire=True
        )
        stage = time.monotonic()
        leaves = []
        for a in range(10):
            top = api.content.create(portal, "Folder", id=f"f{a}", title=f"f{a}")
            api.content.transition(top, "publish")
            for b in range(10):
                middle = api.content.create(top, "Folder", id=f"f{b}", title=f"f{b}")
                api.content.transition(middle, "publish")
                for c in range(10):
                    leaf = api.content.create(
                        middle, "Folder", id=f"f{c}", title=f"f{c}"
                    )
                    api.content.transition(leaf, "publish")
                    leaves.append(leaf)
            transaction.commit()
        counts = {"private": 0}
        for n in range(docs):
            title, description, body, marks = document_text(rng, n, docs, ja)
            doc = api.content.create(
                leaves[n % len(leaves)],
                "Document",
                id=f"d{n}",
                title=title,
                description=description,
                text=RichTextValue(f"<p>{body}</p>", "text/html", "text/x-html-safe"),
            )
            if rng.random() < 0.3:
                counts["private"] += 1
            else:
                api.content.transition(doc, "publish")
            for word, present in marks.items():
                counts[word] = counts.get(word, 0) + int(present)
            if n % 500 == 499:
                transaction.commit()
                check_wall("content")
        transaction.commit()
        record["stages"]["content_seconds"] = time.monotonic() - stage
        record["planted"] = counts

        stage = time.monotonic()
        worker = IndexWorker(
            db,
            PloneSiteSource(),
            settings,
            backend_for=lambda root: backend,
            worker_settings=WorkerSettings(batch_limit=500),
        )
        while True:
            worked = worker.tick()
            transaction.begin()
            marker = build_store.load(portal)
            if getattr(marker, "state", None) == "ready" and not worked:
                break
            check_wall("build")
        record["stages"]["build_seconds"] = time.monotonic() - stage
        stage = time.monotonic()
        backend.maintain(active_table(portal), MaintenancePolicy(retention_seconds=900))
        worker.stop()
        record["stages"]["maintain_seconds"] = time.monotonic() - stage
        record["table_bytes"] = disk_bytes(uri)
        record["rows"] = backend.count_rows(active_table(portal))

        logout()
        catalog = portal.portal_catalog
        deep = "/".join(leaves[-1].getPhysicalPath()[2:])
        path_1 = []
        path_2 = []
        for query in queries["queries"]:
            check_wall("measure")
            text = query["text"]
            times, hits = timed(lambda text=text: len(catalog(SearchableText=text)))
            path_1.append(
                {
                    "id": query["id"],
                    "max": max(times),
                    "median": statistics.median(times),
                    "hits": hits,
                    "pass": max(times) <= PATH_1_LIMIT,
                }
            )
            for where, base in (("root", ""), ("deep", f"/{deep}")):

                def rest(base: str = base, text: str = text) -> Any:
                    browser = Browser(app)
                    browser.handleErrors = False
                    browser.raiseHttpErrors = False
                    browser.addHeader("Accept", "application/json")
                    browser.open(
                        f"{portal.absolute_url()}{base}/@lancedb-search"
                        f"?q={quote(text)}&b_size=25"
                    )
                    return browser.headers["status"], json.loads(browser.contents)

                times, (status, body) = timed(rest)
                path_2.append(
                    {
                        "id": query["id"],
                        "where": where,
                        "status": status,
                        "max": max(times),
                        "median": statistics.median(times),
                        "hits": body.get("items_total"),
                        "pass": max(times) <= PATH_2_LIMIT,
                    }
                )
        record["path_1"] = path_1
        record["path_2"] = path_2
        record["above_report_line"] = sorted(
            {r["id"] for r in path_1 + path_2 if r["max"] > REPORT_ABOVE}
        )
        record["pass"] = all(r["pass"] for r in path_1 + path_2)
    backend.close()
    return record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--docs", type=int, default=50_000)
    parser.add_argument("--wall", type=float, default=4 * 3600)
    parser.add_argument("--name", default="g-timing-gate")
    args = parser.parse_args()
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as work:
        try:
            record = run(args.docs, args.wall, Path(work))
            outcome = "complete"
        except CutOff as exc:
            record = {"docs": args.docs, "cut_off_at": str(exc)}
            outcome = "cut_off_within_budget"
        except Exception as exc:
            # The type only: messages and tracebacks can hold paths.
            record = {"docs": args.docs, "error": type(exc).__name__}
            traceback.print_exc()
            outcome = "harness_failure"
    record["outcome"] = outcome
    record["wall_seconds"] = time.monotonic() - started
    write_result(args.name, record)


if __name__ == "__main__":
    main()
