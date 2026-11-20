"""The index queue processor: records work in the outbox.

CMFCore calls ``index``, ``reindex`` and ``unindex`` while it processes the
index queue, inside the transaction of the edit. The work is written to the
outbox right there, so it commits or aborts with the edit. Nothing is kept
between calls: ``begin`` may run several times in one commit, and
``commit`` runs after the ZODB commit, too late to write anything.

Within one transaction, one uid gets one job: the second call folds its
kind into the first job.

Work is recorded whatever the role of the process; the writer handles it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from collections.abc import Iterable
from typing import Any

import transaction
from Acquisition import aq_chain
from Acquisition import aq_inner
from Products.CMFCore.interfaces import IIndexQueueProcessor
from Products.CMFCore.interfaces import ISiteRoot
from ZODB.POSException import ConflictError
from zope.component.hooks import getSite
from zope.interface import implementer

from collective.lancedb.indexing.outbox import JobKind
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.versions import new_body_version

logger = logging.getLogger(__name__)

#: Reindexing any of these indexes means the text may have changed.
TEXT_ATTRIBUTES = frozenset({"SearchableText", "Title", "Description"})

#: Reindexing only these means only the ACL or the publication dates changed.
FILTER_ATTRIBUTES = frozenset(
    {"allowedRolesAndUsers", "effective", "expires", "effectiveRange"}
)


#: Every input of the standard text indexers (plone.app.contenttypes
#: ``SearchableText`` and its variants, and ``getRemoteUrl``, which reads
#: the link's URL that its text holds), and the index names they are
#: reindexed by. They are body work even when a workflow variable has the
#: same name. Read the indexers again when Plone is upgraded.
BODY_INPUT_NAMES = TEXT_ATTRIBUTES | frozenset(
    {
        "Subject",
        "id",
        "getId",
        "title",
        "description",
        "text",
        "file",
        "remoteUrl",
        "getRemoteUrl",
    }
)


def kind_for(
    attributes: Iterable[str] | None,
    workflow_names: Callable[[], frozenset[str]],
) -> JobKind | None:
    """The kind of work for a (re)index of ``attributes``; None: no work.

    Decided fail closed (spec 11, E0): a reindex leaves the body alone only
    when every name is a filter name or one of the object's workflow
    variables (which the standard text indexers do not read). Any other
    name may change the text. ``workflow_names`` is called only when the
    answer depends on it; when it fails, its names count as unknown.
    """
    names = set(attributes or ())
    if not names or names & BODY_INPUT_NAMES:
        return "upsert"
    rest = names - FILTER_ATTRIBUTES
    if rest:
        try:
            known = workflow_names()
        except ConflictError:
            raise
        except Exception:
            known = frozenset()
        if not rest <= known:
            return "upsert"
    return "security_update" if names & FILTER_ATTRIBUTES else None


def _workflow_names(obj: Any) -> Callable[[], frozenset[str]]:
    def read() -> frozenset[str]:
        from Products.CMFCore.utils import getToolByName

        tool = getToolByName(obj, "portal_workflow")
        return frozenset(tool.getCatalogVariablesFor(obj) or ())

    return read


def _site_of(obj: Any) -> Any:
    # The site the object belongs to, not the site of the request: a script
    # or a request may touch the content of another site.
    for item in aq_chain(aq_inner(obj)):
        if ISiteRoot.providedBy(item):
            return item
    return getSite()


def _now() -> int:
    return time.time_ns() // 1000


@implementer(IIndexQueueProcessor)
class LanceQueueProcessor:
    """Registered as the ``collective.lancedb`` index queue processor."""

    def index(self, obj: Any, attributes: Iterable[str] | None = None) -> None:
        self._record(obj, kind_for(attributes, _workflow_names(obj)))

    def reindex(
        self,
        obj: Any,
        attributes: Iterable[str] | None = None,
        update_metadata: bool = True,
    ) -> None:
        self._record(obj, kind_for(attributes, _workflow_names(obj)))

    def unindex(self, obj: Any) -> None:
        self._record(obj, "delete")

    def begin(self) -> None:
        return None

    def commit(self) -> None:
        return None

    def abort(self) -> None:
        return None

    def _record(self, obj: Any, kind: JobKind | None) -> None:
        if kind is None:
            return
        from plone.uuid.interfaces import IUUID

        uid = IUUID(obj, None)
        if not uid:
            return
        site = _site_of(obj)
        if site is None:
            logger.warning("no site for a changed object; its work is not recorded")
            return
        outbox = get_outbox(site)
        if outbox is None:
            # The add-on is not installed on this site.
            return
        key = ("/".join(site.getPhysicalPath()), uid)
        current = transaction.get()
        try:
            seen: dict[tuple[str, str], str] = current.data(self)
        except KeyError:
            seen = {}
            current.set_data(self, seen)
        job_id = seen.get(key)
        # absorb is False when a savepoint rollback removed the job.
        if job_id is None or not outbox.absorb(job_id, kind):
            seen[key] = outbox.add(uid, kind, now=_now())
        # The current body version changes in the same transaction as the
        # edit (spec 11, E0). An outbox made before the versions existed
        # has none: searches refuse every row until it is made again.
        versions = outbox.body_versions
        if versions is not None:
            if kind == "upsert":
                versions[uid] = new_body_version()
            elif kind == "delete":
                versions.pop(uid, None)
