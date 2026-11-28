"""The backend contract.

A ``typing.Protocol`` rather than a zope interface, so that mypy checks
every implementation and every caller.

Rules for every search method (added by the full-text and vector search):

1. take a ``Predicate`` as a required positional argument;
2. take the table as a ``TableName`` (the caller chooses the table);
3. never return text: uids, generations and scores only (text comes from
   ``fetch_texts``, after the final authorization);
4. say whether the results are exhausted, instead of leaving it to a count;
5. never return tombstones;
6. raise when the table cannot be read, rather than returning nothing;
7. retry once after a refresh when the open version's files vanished.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Literal
from typing import NewType
from typing import Protocol
from typing import runtime_checkable

if TYPE_CHECKING:
    from collective.lancedb.backend.predicate import Predicate
    from collective.lancedb.backend.records import BatchResult
    from collective.lancedb.backend.records import CacheWrite
    from collective.lancedb.backend.records import ChunkKeyPage
    from collective.lancedb.backend.records import ChunkSet
    from collective.lancedb.backend.records import ChunkSetsResult
    from collective.lancedb.backend.records import DocumentRecord
    from collective.lancedb.backend.records import DocumentText
    from collective.lancedb.backend.records import DuplicateReport
    from collective.lancedb.backend.records import FilterUpdate
    from collective.lancedb.backend.records import KeyPage
    from collective.lancedb.backend.records import MaintenancePolicy
    from collective.lancedb.backend.records import MaintenanceReport
    from collective.lancedb.backend.records import RowState
    from collective.lancedb.backend.records import UidPage
    from collective.lancedb.backend.records import VectorPage
    from collective.lancedb.backend.records import WriteBatch
    from collective.lancedb.backend.vector_index import VectorIndexState
    from collective.lancedb.security.current import CurrentVersions
    from collective.lancedb.text.ast import TextQuery
    from collective.lancedb.text.fulltext import FullTextResult

#: The name of a table. Only ``backend.schema`` builds one.
TableName = NewType("TableName", str)

#: What ``chunk_table_shape`` and ``document_table_shape`` find.
TableShape = Literal["current", "older", "other", "missing"]


@runtime_checkable
class LanceBackend(Protocol):
    @property
    def read_only(self) -> bool: ...

    # -- tables ---------------------------------------------------------------

    def table_exists(self, table: TableName) -> bool:
        """Whether the table exists. Never creates it."""
        ...

    def ensure_table(self, table: TableName) -> None:
        """Create the table and its indexes; idempotent.

        Raises ``SchemaMismatch`` if the table exists with other columns.
        """
        ...

    def list_tables(self) -> list[TableName]:
        """The tables of the directory, in name order."""
        ...

    def drop_table(self, table: TableName) -> None:
        """Remove the table; nothing happens if it does not exist."""
        ...

    # -- writes ---------------------------------------------------------------

    def apply(self, table: TableName, batch: WriteBatch) -> BatchResult:
        """Write a batch in at most one commit (two if duplicates are repaired).

        A row is replaced unless its generation is newer than the item's.
        """
        ...

    def delete_rows(self, table: TableName, uids: Sequence[str]) -> int:
        """Remove every row of these uids, tombstones included.

        Only for repairing duplicates and cleaning up a rebuild.
        """
        ...

    # -- reads: search --------------------------------------------------------

    def list_uids(
        self, table: TableName, predicate: Predicate, *, limit: int
    ) -> UidPage:
        """uids of the rows that match ``predicate``, in uid order."""
        ...

    def match_uids(
        self,
        table: TableName,
        predicate: Predicate,
        node: TextQuery,
        *,
        current: CurrentVersions,
        deadline: float | None = None,
        with_scores: bool = False,
    ) -> FullTextResult:
        """Every row that matches ``node`` and ``predicate``, with its rank.
        ``with_scores`` also returns what decided each rank, when the
        backend knows it (for explaining a ranking only).

        Only rows that ``current`` accepts are matched, each checked before
        the rows of one uid are merged (see ``security.current``).

        The result is complete, or says why not (``incomplete``,
        ``lance_timeout``); a partial set is never returned. ``deadline`` is
        a ``time.monotonic()`` value. Raises ``TableMissing`` and the other
        backend errors when the table cannot be read, and ``ValueError``
        when ``node`` is not a text query.
        """
        ...

    # -- reads: maintenance (no text) -----------------------------------------

    def row_states(self, table: TableName, uids: Sequence[str]) -> dict[str, RowState]:
        """The bookkeeping of these uids; uids without a row are left out."""
        ...

    def count_rows(self, table: TableName) -> int:
        """Number of rows, tombstones included."""
        ...

    def unindexed_rows(self, table: TableName) -> int:
        """Rows not yet in an index (the largest count over the indexes)."""
        ...

    def index_segments(self, table: TableName) -> dict[str, int]:
        """Index name -> number of segments, for every index of the table.
        An optimization usually adds a segment for the rows it indexes and
        merges an index that has too many; LanceDB can change the count
        while it writes too. An index whose statistics cannot be
        read is an error: no partial answer."""
        ...

    def fragment_count(self, table: TableName) -> int:
        """The table's fragments: each write adds one, maintenance compacts
        them. ``TableMissing`` without the table."""
        ...

    def find_duplicate_uids(self, table: TableName, *, limit: int) -> DuplicateReport:
        """uids that have more than one row."""
        ...

    # -- reads: the writer's copy of a table ----------------------------------

    def read_records(
        self,
        table: TableName,
        site_id: str,
        *,
        after_uid: str | None = None,
        uids: Sequence[str] | None = None,
        limit: int,
        with_body: bool = True,
    ) -> list[DocumentRecord]:
        """The live documents of ``site_id``, in uid order, at most ``limit``.

        Not a search: no ``Predicate``, and only for copying a table into
        another (a rebuild). ``after_uid`` starts after that uid; ``uids``
        reads only those. Tombstones are left out, and a duplicated uid
        comes once (its newest row). Only the source columns are read, so a
        table whose derived columns differ from the code's can be read.
        An empty list means nothing is left.

        ``with_body=False`` does not read the text columns: the records
        come with an empty title and body and no description. For a caller
        that only compares generations.
        """
        ...

    def first_site_id(self, table: TableName) -> str | None:
        """The site id of some row of a documents table; None when it has
        none. A documents table holds the rows of one site (its name is
        made from the site id), so this finds whose rows a table holds
        without the ZODB."""
        ...

    def row_keys(self, table: TableName, site_id: str) -> list[tuple[str, str]]:
        """(uid, generation) of every live document of ``site_id``, in uid
        order: what a copy of the table must hold. No text."""
        ...

    # -- reads: text after authorization --------------------------------------

    def fetch_texts(
        self,
        table: TableName,
        predicate: Predicate,
        *,
        current: CurrentVersions,
        body_limit: int | None = None,
    ) -> dict[str, DocumentText]:
        """The text of the rows that match ``predicate`` and that ``current``
        accepts, each row checked before the newest of a uid is chosen.

        ``predicate.uids`` is required (``ValueError`` otherwise): text is
        read for named documents only. Rows that do not match (tombstones,
        other sites, other ACL) are left out. ``body_limit`` cuts ``body`` to
        that many characters.
        """
        ...

    # -- chunks (vector search) ------------------------------------------------

    def ensure_chunks_table(self, table: TableName, dimension: int) -> bool:
        """Create the chunks table and its indexes if it does not exist.

        True when it was created. Raises ``SchemaMismatch`` if the table
        exists with another dimension or other columns.
        """
        ...

    def reset_chunks_table(self, table: TableName, dimension: int) -> None:
        """Replace the table by an empty one, possibly of another dimension.

        The table is overwritten, not dropped and created: a reader that has
        it open moves to the new one with its next refresh.
        """
        ...

    def replace_chunk_sets(
        self, table: TableName, documents: TableName, items: Sequence[ChunkSet]
    ) -> ChunkSetsResult:
        """Replace the chunks of several documents in one commit.

        The rows of each set are written and the document's other chunks
        removed. A set is compared with the document's row in ``documents``
        first: an older set is not written (``skipped_stale``), and the
        chunks of a document without a row or with a tombstone are removed
        (``skipped_missing``). The same uid twice is a ``ValueError``.
        """
        ...

    def delete_chunks(self, table: TableName, uids: Sequence[str]) -> int:
        """Remove every chunk of these uids; returns the number of rows."""
        ...

    def update_chunk_filters(
        self, table: TableName, updates: Sequence[FilterUpdate]
    ) -> int:
        """Write the filter columns and the generation of the uids' chunks.

        Vectors are neither read nor written. Rows newer than their update
        are left alone. Returns the number of rows written.
        """
        ...

    def chunk_generations(
        self, table: TableName, uids: Sequence[str]
    ) -> dict[str, str]:
        """uid -> generation of its chunks; uids without chunks are left out."""
        ...

    def scan_document_keys(
        self, table: TableName, site_id: str, *, after_uid: str | None, limit: int
    ) -> KeyPage:
        """The keys of ``site_id``'s rows after ``after_uid``, in uid order,
        at most ``limit`` rows (stopped by the backend, not after reading
        everything). Every row of a duplicated uid is returned."""
        ...

    def document_keys(
        self, table: TableName, site_id: str, uids: Sequence[str], *, limit: int
    ) -> KeyPage:
        """The keys of the rows of ``uids``, at most ``limit`` rows (stopped
        by the backend). Every row of a duplicated uid is returned."""
        ...

    def count_live_rows(self, table: TableName, site_id: str) -> int:
        """The number of ``site_id``'s rows that are not tombstones."""
        ...

    def chunk_keys(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> ChunkKeyPage:
        """The keys of the chunks of ``uids``, in (uid, chunk_index) order,
        at most ``limit`` rows (stopped by the backend)."""
        ...

    def chunk_table_shape(self, table: TableName, dimension: int) -> TableShape:
        """Whether the chunks table has every column of this version
        (``current``), has the older shape without the key column
        (``older``), has another shape
        (``other``: another dimension, or columns unknown here), or does
        not exist (``missing``). The whole schema is compared with the one
        expected for ``dimension``."""
        ...

    def add_chunk_columns(
        self,
        table: TableName,
        dimension: int,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        """Give an ``older`` chunks table the columns it lacks (the key, the
        dates), empty, in one commit; returns the shape found afterwards.
        A table of another shape is left alone. ``may_continue`` is asked
        before each try (a commit conflict is tried again): when it says
        no, nothing more is begun and ``WriteStopped`` is raised."""
        ...

    def document_table_shape(self, table: TableName) -> TableShape:
        """Whether the documents table has every column of this version
        (``current``), has the shape before the dates (``older``), has
        another shape (``other``) or does not exist (``missing``)."""
        ...

    def add_document_columns(
        self,
        table: TableName,
        *,
        may_continue: Callable[[], bool] | None = None,
    ) -> TableShape:
        """Give an ``older`` documents table the dates, empty, in one commit;
        returns the shape found afterwards. Another shape is left alone.
        ``may_continue`` is asked before each try; when it says no, nothing
        more is begun and ``WriteStopped`` is raised."""
        ...

    def chunk_vectors(
        self, table: TableName, uids: Sequence[str], *, limit: int
    ) -> dict[str, dict[str, list[float]]]:
        """uid -> {key: vector} of the chunks of ``uids`` that have a key,
        at most ``limit`` rows; empty when the table has no key column."""
        ...

    def chunk_uids_between(
        self,
        table: TableName,
        *,
        after_uid: str | None,
        through_uid: str | None,
        without: Sequence[str],
        limit: int,
    ) -> list[str]:
        """The uids, in order, that have chunks in the table, after
        ``after_uid`` and up to ``through_uid`` (included; None leaves that
        side open), apart from those named in ``without``.

        This reads what is in the table, not what is asked for: it finds
        the chunks of documents that are gone. At most ``limit`` rows are
        read, whichever they are, so the answer may lack uids; it never
        names one that is not there.
        """
        ...

    def count_chunks(self, table: TableName) -> int:
        """Number of rows of the chunks table."""
        ...

    def vector_index_state(self, table: TableName) -> VectorIndexState | None:
        """The chunks table's index of the vectors, or None without one.
        ``VectorIndexUnreadable`` when its list of indexes cannot be read."""
        ...

    def build_vector_index(self, table: TableName) -> str:
        """Make the chunks table's index of the vectors, or make it again.
        Returns ``below_threshold``, ``created``, ``retrained``,
        ``not_committed`` or the type name of the error the call raised
        (the result is read from the table afterwards). Writers only."""
        ...

    def search_vector(
        self,
        table: TableName,
        predicate: Predicate,
        query: Sequence[float],
        *,
        limit: int,
        offset: int = 0,
    ) -> VectorPage:
        """The chunks nearest to ``query`` among those matching ``predicate``.

        Cosine distance over the matching rows (the filter is applied
        first), ordered by (distance, uid, chunk_index). With the table's
        approximate index (``backend.vector_index``) the candidates are
        a fixed number of the nearest rows it finds; without it, or with
        an index of another kind, every matching row is compared. Follows
        the rules for search methods above. A query of another dimension
        is a ``ValueError``.
        """
        ...

    # -- vector cache -------------------------------------------------------------

    def ensure_cache_table(
        self, table: TableName, dimension: int, metadata: bytes
    ) -> bool:
        """Create the cache table with its key index; True when it was created.

        Raises ``SchemaMismatch`` if the table exists with other columns or
        another fingerprint (``metadata``).
        """
        ...

    def cache_metadata(self, table: TableName) -> bytes | None:
        """The fingerprint stored with the cache table; None if it has none."""
        ...

    def cache_dimension(self, table: TableName) -> int | None:
        """The width of the cache table's vectors; None when its columns are
        not those of a cache table (a key and fixed-width float32 vectors)."""
        ...

    def lookup_cache(
        self, table: TableName, keys: Sequence[str]
    ) -> dict[str, list[float]]:
        """The vectors of the keys the cache table has, by key.

        A key that is not a cache key is a ``ValueError``.
        """
        ...

    def add_cache_rows(
        self, table: TableName, rows: Sequence[tuple[str, Sequence[float]]]
    ) -> CacheWrite:
        """Add the rows whose key the table does not have yet.

        A row never replaces one with the same key. Of rows with the same
        key in one call the first is kept. A key that is not a cache key,
        or a vector of another dimension, is a ``ValueError``.
        """
        ...

    def cache_batches(
        self, table: TableName, *, batch_size: int
    ) -> Iterator[list[tuple[str, list[float]]]]:
        """Every row of the cache table, ``batch_size`` rows at a time, from
        the version open when the iteration starts."""
        ...

    # -- versions -------------------------------------------------------------

    def version(self, table: TableName) -> int:
        """The version the cached handle has open (no I/O)."""
        ...

    def refresh(self, table: TableName) -> int:
        """Move the cached handle to the latest version and return it."""
        ...

    # -- maintenance ----------------------------------------------------------

    def maintain(
        self,
        table: TableName,
        policy: MaintenancePolicy,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> MaintenanceReport:
        """Index new rows, merge index segments, compact, remove old versions.

        ``should_continue`` is asked before every step; when it says no, the
        remaining steps are skipped and the report says it was interrupted.
        """
        ...

    def close(self) -> None: ...
