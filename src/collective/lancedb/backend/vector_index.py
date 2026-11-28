"""The approximate index of the chunks table's vectors.

Everything about it is here: its kind and how it is made, how a search
uses it, and how the page is cut from its candidates. The chunks table's
schema and its other indexes do not name it; an index of another kind is
bypassed (every matching row compared, as without an index) until it is
made again, so a later version may change the kind here alone.

The index is made only by the administrator's action, never by the
regular maintenance, which adds new rows to it and merges its segments.
"""

from __future__ import annotations

import enum
import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from typing import Final

from ZODB.POSException import ConflictError

from collective.lancedb.backend.chunks import vector_page
from collective.lancedb.backend.errors import BackendReadError
from collective.lancedb.backend.records import VectorPage

logger = logging.getLogger(__name__)

VECTOR_COLUMN = "vector"
#: The kind of index the search uses, and its distance.
INDEX_TYPE = "IvfSq"
DISTANCE: Final = "cosine"
#: An index is made only for a table of at least this many rows: below,
#: comparing every row is about as fast (measured on synthetic data, one
#: core). A table that falls below it keeps its index.
MIN_ROWS = 30_000
#: Partitions searched at least; with no upper bound (0), more are
#: searched until the page is filled, so a narrow ACL still finds rows.
MINIMUM_NPROBES = 20
MAXIMUM_NPROBES = 0
#: The candidates' distances are those of the stored vectors.
REFINE_FACTOR = 1
#: Candidates read for every page: the most rows a vector search asks for
#: (``vector.search``'s rounds). The same rows are read whatever the page,
#: so that pages cut from them neither overlap nor leave rows out.
DEPTH = 1_800

#: The results of the action.
BELOW_THRESHOLD = "below_threshold"
CREATED = "created"
RETRAINED = "retrained"
#: The call returned, but no new index is committed.
NOT_COMMITTED = "not_committed"


class Route(enum.Enum):
    #: No index of the vectors: every matching row is compared.
    FLAT = "flat"
    #: An index the search does not use (another kind or distance, or one
    #: it cannot read): every matching row is compared, said explicitly.
    BYPASS = "bypass"
    INDEX = "index"


class VectorIndexUnreadable(BackendReadError):
    """The table's list of indexes cannot be read."""


@dataclass(frozen=True)
class VectorIndexState:
    """The index as the table reports it (for the status page)."""

    index_type: str
    distance: str | None
    segments: int
    indexed_rows: int
    unindexed_rows: int


_warned: set[tuple[str, str]] = set()
_warned_lock = threading.Lock()


def _configs(table: Any) -> list[Any]:
    try:
        return list(table.list_indices())
    except ConflictError:
        raise
    except Exception as exc:
        raise VectorIndexUnreadable(
            f"the indexes of {table_label(table)} cannot be read ({type(exc).__name__})"
        ) from exc


def table_label(table: Any) -> str:
    return str(getattr(table, "name", "the chunks table"))


def _vector_configs(configs: Iterable[Any]) -> tuple[Any | None, bool]:
    """The index of the vector column, and whether an index of unknown
    columns was found."""
    found = None
    unknown = False
    for config in configs:
        columns = getattr(config, "columns", None)
        if not isinstance(columns, list | tuple):
            unknown = True
            continue
        if list(columns) == [VECTOR_COLUMN]:
            found = config
    return found, unknown


def _metric(config: Any) -> str | None:
    details = getattr(config, "index_details", None)
    metric = details.get("metric_type") if isinstance(details, dict) else None
    return metric.lower() if isinstance(metric, str) else None


def vector_route(table: Any, name: str) -> Route:
    """How a search of ``table`` (named ``name`` in the log) reads it,
    from the indexes committed in the version the handle has open."""
    config, unknown = _vector_configs(_configs(table))
    if config is None and not unknown:
        return Route.FLAT
    if config is None:
        _warn_once(name, "an index of unknown columns")
        return Route.BYPASS
    index_type = getattr(config, "index_type", None)
    metric = _metric(config)
    if index_type != INDEX_TYPE or metric != DISTANCE:
        _warn_once(name, f"an index {index_type!s} of distance {metric!s}")
        return Route.BYPASS
    return Route.INDEX


def _warn_once(name: str, what: str) -> None:
    with _warned_lock:
        if (name, what) in _warned:
            return
        _warned.add((name, what))
    logger.warning(
        "%s has %s, which vector search does not use: every matching row is"
        " compared; build the vector index again",
        name,
        what,
    )


def apply_route(builder: Any, route: Route) -> Any:
    """The search arguments of ``route``."""
    if route is Route.INDEX:
        return (
            builder.minimum_nprobes(MINIMUM_NPROBES)
            .maximum_nprobes(MAXIMUM_NPROBES)
            .refine_factor(REFINE_FACTOR)
        )
    if route is Route.BYPASS:
        return builder.bypass_vector_index()
    return builder


def wanted_rows(route: Route, *, limit: int, offset: int) -> int:
    """How many rows a search on ``route`` asks for."""
    if route is Route.INDEX:
        return DEPTH + 1
    return offset + limit + 1


def index_page(
    scored: Iterable[tuple[float, Any]],
    *,
    limit: int,
    offset: int,
    depth: int = DEPTH,
) -> VectorPage:
    """The page cut from the first ``depth`` candidates, ordered by
    (distance, uid, chunk_index).

    ``scored`` are the rows of one search that asked for ``depth + 1``.
    Fewer came back only when every matching row was seen; only then can
    the page say it reached the end. Which of many rows at the same
    distance as the ``depth``-th one is a candidate is the index's choice.
    """
    rows = list(scored)
    complete = len(rows) <= depth
    ordered = sorted(
        rows, key=lambda item: (item[0], item[1]["uid"], item[1]["chunk_index"])
    )
    page = vector_page(ordered[:depth], limit=limit, offset=offset)
    return VectorPage(hits=page.hits, exhausted=complete and page.exhausted)


def vector_index_state(table: Any) -> VectorIndexState | None:
    """The table's index of the vectors, or None. Raises
    ``VectorIndexUnreadable`` when the list of indexes cannot be read."""
    config, _ = _vector_configs(_configs(table))
    if config is None:
        return None
    return VectorIndexState(
        index_type=str(getattr(config, "index_type", "")),
        distance=_metric(config),
        segments=int(getattr(config, "num_segments", 0) or 0),
        indexed_rows=int(getattr(config, "num_indexed_rows", 0) or 0),
        unindexed_rows=int(getattr(config, "num_unindexed_rows", 0) or 0),
    )


class _Unknown:
    """The list of indexes could not be read: whether there was an index
    is not known."""


UNKNOWN = _Unknown()


def _uuid(table: Any) -> str | _Unknown | None:
    """The id of the index of the vectors, None without one, ``UNKNOWN``
    when the list cannot be read (the index can still be made again)."""
    try:
        config, _ = _vector_configs(_configs(table))
    except VectorIndexUnreadable:
        return UNKNOWN
    return None if config is None else str(getattr(config, "index_uuid", "") or "")


def build_vector_index(table: Any) -> str:
    """Make the index of ``table``'s vectors, or make it again (the
    partitions are trained afresh). Returns the result's word.

    The result is what the table says afterwards: a call that failed may
    have committed the index, and one that returned may not have. Only an
    index seen afterwards that is not the one seen before counts as made;
    when the index before could not be read, only a call that returned
    does. A ConflictError goes up.
    """
    from lancedb.index import IvfSq

    before = _uuid(table)
    if before is None and int(table.count_rows()) < MIN_ROWS:
        return BELOW_THRESHOLD
    error: Exception | None = None
    try:
        table.create_index(
            VECTOR_COLUMN, config=IvfSq(distance_type=DISTANCE), replace=True
        )
    except ConflictError:
        raise
    except Exception as exc:
        error = exc
    try:
        table.checkout_latest()
    except ConflictError:
        raise
    except Exception:
        logger.warning("the chunks table could not be read after the index was made")
    after = _uuid(table)
    if isinstance(after, str):
        if before is None:
            return CREATED
        if isinstance(before, str) and after != before:
            return RETRAINED
        if isinstance(before, _Unknown) and error is None:
            return CREATED
    if error is not None:
        return type(error).__name__
    return NOT_COMMITTED
