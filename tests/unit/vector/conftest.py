"""A small world for the embedding tick: fake tables, a fake model, a state."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from typing import Any

import pytest

from collective.lancedb.backend.fake import FakeBackend
from collective.lancedb.backend.predicate import ANY_TIME
from collective.lancedb.backend.predicate import UNRESTRICTED
from collective.lancedb.backend.predicate import Predicate
from collective.lancedb.backend.predicate import Tokens
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import VectorHit
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.backend.schema import chunks_table_name
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.fake import FakeEmbeddingProvider
from collective.lancedb.indexing.versions import BODY_CONTRACT
from collective.lancedb.vector.state import VectorState
from collective.lancedb.vector.state import new_record
from collective.lancedb.vector.vectorize import TickContext
from collective.lancedb.vector.vectorize import VectorizeReport
from collective.lancedb.vector.vectorize import after_apply_changes
from collective.lancedb.vector.vectorize import run_tick

SITE = "/site"
NOW = datetime(2026, 4, 11, tzinfo=UTC)
#: Tokens of text per chunk with the world's fake model.
BUDGET = 4
DIMENSION = 8


def gen(number: int) -> str:
    return f"{number:016x}"


def body_of(chunks: int, word: str = "w") -> str:
    """A body that splits into exactly ``chunks`` chunks."""
    return " ".join([word] * (BUDGET * chunks))


class Backend(FakeBackend):
    """Counts the chunk writes and can be told to fail them."""

    def __init__(self) -> None:
        super().__init__()
        self.replaces: list[list[str]] = []
        self.fail_replace: set[str] = set()
        self.body_reads: list[list[str] | None] = []

    def replace_chunk_sets(self, table: Any, documents: Any, items: Any) -> Any:
        self.replaces.append([item.uid for item in items])
        if any(item.uid in self.fail_replace for item in items):
            raise RuntimeError("the chunks table refused the write")
        return super().replace_chunk_sets(table, documents, items)

    def read_records(self, table: Any, site_id: str, **kw: Any) -> Any:
        if kw.get("with_body", True):
            self.body_reads.append(kw.get("uids"))
        return super().read_records(table, site_id, **kw)


class Keep:
    def __init__(self, world: World) -> None:
        self._world = world

    def may_continue(self) -> bool:
        return self._world.keep_ok


class Model(FakeEmbeddingProvider):
    """Tells the world about every call, so that time can pass in it."""

    world: World

    def embed_passages(self, texts: Any) -> Any:
        self.world.on_embed(list(texts))
        return super().embed_passages(texts)

    def offsets(self, text: str) -> list[tuple[int, int]]:
        if "unsplittable" in text:
            raise RuntimeError("the tokenizer failed on this text")
        return super().offsets(text)


class World:
    documents = documents_table_name(SITE)
    chunks = chunks_table_name(SITE)

    def __init__(self) -> None:
        self.backend = Backend()
        self.backend.ensure_table(self.documents)
        self.model = Model(
            dimension=DIMENSION,
            max_tokens=BUDGET + 2,
            prefix_tokens=2,
            fail_on=("poison",),
        )
        self.model.world = self
        self.state = VectorState(new_record())
        self.contract = EmbeddingContract(
            self.model.model_id, DIMENSION, "l2", "chunks-1", "sentence-1"
        )
        self.blocker: str | None = None
        self.writes_held = False
        self.epoch: int | None = 1
        self.lease = True
        self.keep_ok = True
        self.now = 0.0
        #: Seconds that pass with every call to the model.
        self.seconds_per_call = 0.0
        self.inside_keepalive = False
        self.calls_outside_keepalive = 0
        self.keepalives = 0
        self.embed_sizes: list[int] = []
        #: Run right after the n-th call to the model (from 1).
        self.after_call: dict[int, Any] = {}
        #: The vector cache the tick looks up; None: no cache.
        self.cache: Any = None
        #: The model's description, as a site gives it: the tick then keys
        #: the chunks and uses a document's own vectors again.
        self.cache_spec: Any = None

    # -- time and the lease -----------------------------------------------------

    def on_embed(self, texts: list[str]) -> None:
        if not self.inside_keepalive:
            self.calls_outside_keepalive += 1
        self.embed_sizes.append(len(texts))
        self.now += self.seconds_per_call
        hook = self.after_call.get(len(self.embed_sizes))
        if hook is not None:
            hook()

    @contextmanager
    def keepalive(self) -> Iterator[Keep]:
        self.keepalives += 1
        self.inside_keepalive = True
        try:
            yield Keep(self)
        finally:
            self.inside_keepalive = False

    # -- documents ---------------------------------------------------------------

    def doc(
        self,
        uid: str,
        generation: int = 1,
        *,
        chunks: int = 1,
        body: str | None = None,
        acl: tuple[str, ...] = ("Anonymous",),
    ) -> DocumentRecord:
        # One word, so one token, whatever characters the uid has.
        word = "".join(character for character in uid if character.isalnum())
        text = body_of(chunks, f"{word}g{generation}") if body is None else body
        # The body version follows the generation: each written body has
        # its own version, as an edit gives one.
        return DocumentRecord(
            SITE,
            uid,
            gen(generation),
            "t",
            None,
            text,
            FilterColumns(acl, None, None),
            body_version=generation,
            body_contract=BODY_CONTRACT,
        )

    def acl(self, uid: str, generation: int, *acl: str) -> FilterUpdate:
        return FilterUpdate(SITE, uid, gen(generation), FilterColumns(acl, None, None))

    def gone(self, uid: str, generation: int) -> Tombstone:
        return Tombstone(SITE, uid, gen(generation))

    def write(self, *items: Any, tell: bool = True) -> BatchResult:
        """Write to the documents table; ``tell=False`` leaves the vector
        side unaware (rows that were there before vector search)."""
        batch = WriteBatch(
            upserts=tuple(i for i in items if isinstance(i, DocumentRecord)),
            deletes=tuple(i for i in items if isinstance(i, Tombstone)),
            filter_updates=tuple(i for i in items if isinstance(i, FilterUpdate)),
            indexed_at=NOW,
        )
        result = self.backend.apply(self.documents, batch)
        if tell:
            after_apply_changes(self.state, self.backend, self.chunks, batch, result)
        return result

    # -- the tick ----------------------------------------------------------------

    def context(self) -> TickContext:
        return TickContext(
            state=self.state,
            site_id=SITE,
            documents=self.documents,
            chunks=self.chunks,
            writes_held=self.writes_held,
            blocker=self.blocker,
            contract=self.contract,
            epoch=self.epoch,
            provider=self.model,
            cache=self.cache,
            cache_spec=self.cache_spec,
        )

    def tick(self) -> VectorizeReport:
        return run_tick(
            self.context(),
            self.backend,
            clock=lambda: self.now,
            lease_ok=lambda: self.lease,
            keepalive=self.keepalive,
        )

    def run(self, limit: int = 200) -> list[VectorizeReport]:
        """Tick until a tick neither makes progress nor fails anything (a
        worker waits after such a tick, and ticks again later)."""
        reports = []
        for _ in range(limit):
            report = self.tick()
            reports.append(report)
            if not report.progressed and not report.failed:
                return reports
        raise AssertionError(f"not settled after {limit} ticks")

    def ready(self, *documents: DocumentRecord) -> World:
        """Enable vector search and embed ``documents`` completely."""
        self.write(*documents, tell=False)
        self.run()
        assert self.state.state == "ready"
        self.embed_sizes.clear()
        self.keepalives = 0
        self.backend.replaces.clear()
        self.backend.body_reads.clear()
        self.model.calls.clear()
        return self

    # -- what is in the chunks table -----------------------------------------------

    def hits(self, *tokens: str) -> list[VectorHit]:
        acl: Any = Tokens(tokens) if tokens else UNRESTRICTED
        page = self.backend.search_vector(
            self.chunks,
            Predicate(SITE, acl, ANY_TIME),
            [1.0] + [0.0] * (DIMENSION - 1),
            limit=10_000,
        )
        return sorted(page.hits, key=lambda hit: (hit.uid, hit.chunk_index))

    def chunk_counts(self, *tokens: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for hit in self.hits(*tokens):
            counts[hit.uid] = counts.get(hit.uid, 0) + 1
        return counts

    def generations(self) -> dict[str, str]:
        return {hit.uid: hit.generation for hit in self.hits()}

    def embedded_texts(self) -> list[str]:
        return [text for role, texts in self.model.calls for text in texts]


@pytest.fixture
def world() -> World:
    return World()
