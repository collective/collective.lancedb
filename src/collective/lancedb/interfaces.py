"""Interfaces of collective.lancedb."""

from collections.abc import Iterable

from zope import schema
from zope.interface import Interface
from zope.interface import Invalid
from zope.publisher.interfaces.browser import IDefaultBrowserLayer

from collective.lancedb.backend.freshness import FreshnessSettings
from collective.lancedb.embedding.models import DEFAULT_MODEL
from collective.lancedb.vector.rerank import RerankCandidate as RerankCandidate
from collective.lancedb.vector.rerank import RerankQuery as RerankQuery

#: The lowest retention an administrator may set, in seconds.
RETENTION_FLOOR = 300
#: The time margin above a reader's refresh and grace.
RETENTION_MARGIN = 60
OPTIMIZE_ROWS_FLOOR = 100


def retention_reader_bound(settings: FreshnessSettings | None = None) -> int:
    """The retention a reader needs: old versions must outlive the time a
    reader may keep reading them before it refreshes and gives up."""
    found = settings or FreshnessSettings()
    return int(found.refresh_interval + found.stale_grace + RETENTION_MARGIN)


def retention_minimum() -> int:
    return max(RETENTION_FLOOR, retention_reader_bound())


def valid_vector_model(value: str) -> bool:
    """Whether ``value`` names an embedding model this process knows.

    The spelling must be the registered or listed one: the same model under
    another spelling would be another model in the record of what was
    embedded. Without the embedding library only the registered models are
    known, and any other id is refused here.
    """
    from collective.lancedb.embedding.models import UnknownModel
    from collective.lancedb.embedding.provider import resolve_spec

    try:
        resolve_spec(value)
    except UnknownModel as exc:
        raise Invalid(str(exc)) from exc
    return True


class ICollectiveLancedbLayer(IDefaultBrowserLayer):
    """Marker interface for the browser layer of this add-on."""


class IHybridReranker(Interface):
    """Reorders the hybrid ranking of a search (the search page set to
    hybrid, ``@lancedb-search`` with ``mode=hybrid``).

    Looked up as a multi-adapter of the site and the current request;
    register it for your add-on's browser layer so that it runs on the
    sites that installed it. It runs in the request's thread: keep its own
    time (time out a call to another service and raise). An exception, or
    an answer that is not a reordering of the candidates, leaves the fused
    order. Until the 1.0 release this interface may still change.
    """

    def rerank(  # type: ignore[empty-body]
        query: RerankQuery, candidates: tuple[RerankCandidate, ...]
    ) -> Iterable[str]:
        """The uids of ``candidates`` in the new order, best first.

        ``query`` is a ``RerankQuery``; ``candidates`` a tuple of
        ``RerankCandidate`` in the fused order: every hit the user may
        find, before the ranking is cut to a page's depth. Answer with an
        iterable of uids (not a string). The candidates left out follow in
        the fused order; a uid that is not a candidate, or is there twice,
        makes the whole answer ignored.
        """


class ILanceDBSettings(Interface):
    """The settings an administrator may change (registry prefix
    ``collective.lancedb``). Only values something reads are here."""

    retention_seconds = schema.Int(
        title="Retention of old table versions (seconds)",
        description=(
            "How long the files of old table versions are kept after an "
            "optimization. Readers on other hosts may still read them; the "
            "value cannot be lower than their refresh time plus a margin."
        ),
        default=900,
        min=retention_minimum(),
        required=True,
    )
    optimize_rows = schema.Int(
        title="Rows written before an optimization",
        description="Optimize the table after this many written rows.",
        default=1000,
        min=OPTIMIZE_ROWS_FLOOR,
        required=True,
    )
    vector_enabled = schema.Bool(
        title="Vector and hybrid search",
        description=(
            "Embed the documents and offer the search modes vector and "
            "hybrid. Needs the extra [vector] and a number of embedding "
            "threads on the hosts that embed."
        ),
        default=False,
        required=False,
    )
    vector_model = schema.TextLine(
        title="Embedding model",
        description=(
            "The model the documents are embedded with. After a change the "
            "stored vectors no longer fit, and vector search stays off "
            "until they are rebuilt."
        ),
        default=DEFAULT_MODEL,
        constraint=valid_vector_model,
        required=True,
    )
    site_search_mode = schema.Choice(
        title="Ranking of the search page",
        description=(
            "keyword: the full-text ranking. hybrid: the full-text and the "
            "vector ranking fused, when vector search is available; "
            "otherwise the full-text ranking. Only for results sorted by "
            "relevance. Live search, collections and the REST searches "
            "keep the full-text ranking."
        ),
        values=("keyword", "hybrid"),
        default="keyword",
        required=True,
    )
    site_search_require_text = schema.Bool(
        title="Search page: ask for words",
        description=(
            "When on, the search page does not search when the search text "
            "is empty or only spaces and no filter was chosen, and asks for "
            "words instead. A filter chosen by the visitor (a tag, a "
            "location, a content type, a date) is still searched without "
            "words, as before. Live search and the REST searches are not "
            "changed."
        ),
        default=False,
        required=False,
    )
