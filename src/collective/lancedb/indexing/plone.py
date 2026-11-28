"""The worker's link to Plone: sites, objects and what to write for them.

This is the one module of the indexing code that touches Plone. A site is
opened for one tick with its site hook, a request and the system user, so
that private content is read like any other and the result does not depend
on who triggered the work.
"""

from __future__ import annotations

import importlib
import logging
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import AbstractContextManager
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

from collective.lancedb.backend.interfaces import TableName
from collective.lancedb.backend.records import BatchResult
from collective.lancedb.backend.records import DocumentRecord
from collective.lancedb.backend.records import FilterColumns
from collective.lancedb.backend.records import FilterUpdate
from collective.lancedb.backend.records import Tombstone
from collective.lancedb.backend.records import WriteBatch
from collective.lancedb.catalog.dates import naive_as_local
from collective.lancedb.catalog.dates import utc_like_catalog
from collective.lancedb.indexing import versions
from collective.lancedb.indexing.lease import KeepAlive
from collective.lancedb.indexing.outbox import Outbox
from collective.lancedb.indexing.outbox import Work
from collective.lancedb.indexing.outbox import get_outbox
from collective.lancedb.indexing.state import WriterState
from collective.lancedb.indexing.state import ensure_writer_state
from collective.lancedb.indexing.upkeep import UpkeepSettings
from collective.lancedb.indexing.versions import contract_behind
from collective.lancedb.indexing.versions import new_body_version
from collective.lancedb.site import active_table
from collective.lancedb.site import site_id_of

if TYPE_CHECKING:
    from collective.lancedb.indexing.worker import AfterCommitResult

logger = logging.getLogger(__name__)

#: Raise when extract_document reads other fields or builds values in
#: another way; the manifest records it.
EXTRACTOR_VERSION = "extract-3"


#: The request that makes the vector index (``vectorize.INDEX_ACTION``).
INDEX_REQUEST = "vector_index"


def _vectorize() -> Any:
    """The vector side of the worker, looked up in this one
    place. It is imported with the first write; it loads no embedding
    library until vector search is switched on."""
    return importlib.import_module("collective.lancedb.vector.vectorize")


def resolve_object(site: Any, uid: str) -> Any:
    """The object with ``uid``, as it is now, or None.

    The path comes from the catalog's UID index; the object is traversed
    from the application root and must carry the same uid. Traversing the
    path in one go avoids an acquired namesake (a view with the site's
    name, for example) standing in for the object.
    """
    from plone.app.uuid.utils import uuidToPhysicalPath
    from plone.uuid.interfaces import IUUID

    path = uuidToPhysicalPath(uid)
    if not path:
        return None
    root = site.getPhysicalRoot()
    try:
        obj = root.unrestrictedTraverse(path.lstrip("/"), None)
    except (KeyError, AttributeError):
        return None
    except Exception as exc:
        if type(exc).__name__ == "NotFound":
            return None
        raise
    if obj is None or IUUID(obj, None) != uid:
        return None
    return obj


def _value(wrapper: Any, name: str) -> Any:
    value = getattr(wrapper, name, None)
    # Indexers hand out methods for some attributes; passing the method on
    # instead of calling it would silently empty the column.
    return value() if callable(value) else value


#: The date columns of a row, each read as the catalog's index of the same
#: name reads it.
DATE_COLUMNS = ("effective", "expires", "created", "modified")


def naive_settings(catalog: Any) -> dict[str, bool | None]:
    """How the catalog reads a naive ``datetime`` for each date column."""
    return {name: naive_as_local(catalog, name) for name in DATE_COLUMNS}


def _date(value: Any, naive_as_local: bool | None) -> datetime | None:
    return utc_like_catalog(value, naive_as_local)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _indexable(obj: Any, catalog: Any) -> Any:
    from plone.indexer.interfaces import IIndexableObject
    from zope.component import queryMultiAdapter

    return queryMultiAdapter((obj, catalog), IIndexableObject) or obj


def extract_filter_columns(
    obj: Any, catalog: Any, naive: Mapping[str, bool | None] | None = None
) -> FilterColumns:
    """The ACL and the publication dates only; the text indexer is not run.

    ``naive`` is ``naive_settings(catalog)``, read once by a caller that
    extracts many documents; read here otherwise.
    """
    if naive is None:
        naive = naive_settings(catalog)
    wrapper = _indexable(obj, catalog)
    tokens = _value(wrapper, "allowedRolesAndUsers") or ()
    return FilterColumns(
        allowed_roles_and_users=tuple(str(token) for token in tokens),
        effective=_date(_value(wrapper, "effective"), naive.get("effective")),
        expires=_date(_value(wrapper, "expires"), naive.get("expires")),
    )


def extract_document(
    obj: Any,
    catalog: Any,
    *,
    site_id: str,
    generation: str,
    uid: str,
    body_version: int,
    naive: Mapping[str, bool | None] | None = None,
) -> DocumentRecord:
    """The document as the catalog would index it.

    ``body_version`` is the document's current version, read by the caller
    in the same transaction as ``obj``: the record holds the
    text together with the version that text has.
    """
    if not isinstance(body_version, int) or isinstance(body_version, bool):
        raise ValueError("an extracted document needs its body version")
    if naive is None:
        naive = naive_settings(catalog)
    wrapper = _indexable(obj, catalog)
    description = _value(wrapper, "Description")
    return DocumentRecord(
        site_id=site_id,
        uid=uid,
        generation=generation,
        title=_text(_value(wrapper, "Title")),
        description=_text(description) if description else None,
        body=_text(_value(wrapper, "SearchableText")),
        filters=extract_filter_columns(obj, catalog, naive),
        body_version=body_version,
        body_contract=versions.BODY_CONTRACT,
        created=_date(_value(wrapper, "created"), naive.get("created")),
        modified=_date(_value(wrapper, "modified"), naive.get("modified")),
    )


#: The results of the action ``vector_index`` that made an index.
_INDEX_MADE = frozenset({"created", "retrained"})


@dataclass
class PloneSession:
    """One site during one tick."""

    site: Any
    site_id: str
    table: TableName
    outbox: Outbox
    state: WriterState
    #: Epoch seconds; the worker's clock, so tests control time.
    clock: Callable[[], float] = time.time
    _naive_settings: dict[str, bool | None] | None = field(
        default=None, init=False, repr=False
    )

    def begin_tick(self, now_us: int) -> None:
        """The start of this site's tick (in its transaction): start a build
        the marker asks for, in the same transaction."""
        from collective.lancedb.catalog.build import sync_build_state

        sync_build_state(self.site, self.outbox, now_us=now_us)

    def build_op(self, work: Work) -> DocumentRecord | Tombstone | FilterUpdate:
        obj = resolve_object(self.site, work.uid)
        if obj is None:
            return Tombstone(self.site_id, work.uid, work.generation)
        catalog = self.site.portal_catalog
        if work.kind == "security_update":
            return FilterUpdate(
                self.site_id,
                work.uid,
                work.generation,
                extract_filter_columns(obj, catalog, self._naive(catalog)),
            )
        # A delete whose object exists again is written as the document.
        return extract_document(
            obj,
            catalog,
            site_id=self.site_id,
            generation=work.generation,
            uid=work.uid,
            body_version=self._body_version(work.uid),
            naive=self._naive(catalog),
        )

    def _naive(self, catalog: Any) -> Mapping[str, bool | None]:
        """The catalog's settings for naive dates, read once a tick (the
        session lasts one tick)."""
        if self._naive_settings is None:
            self._naive_settings = naive_settings(catalog)
        return self._naive_settings

    def _body_version(self, uid: str) -> int:
        """The current body version of ``uid``, read in this tick's
        transaction, the one the object is read in. Only a document that
        has none gets one here (a build, or an outbox emptied by an
        uninstall); an edit of the same document in another transaction
        then conflicts on the same key."""
        versions = self.outbox.body_versions
        if versions is None:
            # An outbox from before the versions: no version can be kept,
            # and searches use no row until the outbox is made again.
            return new_body_version()
        found = versions.get(uid)
        if found is None:
            found = versions[uid] = new_body_version()
        return int(found)

    def reconcile(self, backend: Any, *, now: float, page: int, interval: float) -> Any:
        """One range of the reconciliation; the caller
        commits."""
        from collective.lancedb.indexing import reconcile

        step = reconcile.step(self, backend, now=now, page=page, interval=interval)
        if step.finished:
            # The chunks are compared at the end of every pass, in the same
            # transaction; nothing when vector search is off.
            _vectorize().request_rescan(self.site)
        return step

    def build_uids(self, after: str | None, limit: int) -> list[str]:
        """The next uids of the catalog's UID index after ``after``."""
        from collective.lancedb.indexing.worker import BuildUnavailable

        try:
            index = self.site.portal_catalog._catalog.indexes["UID"]._index
        except (AttributeError, KeyError) as exc:
            raise BuildUnavailable("uid_index_missing") from exc
        keys = index.keys(min=after, excludemin=True) if after else index.keys()
        return [str(uid) for _, uid in zip(range(limit), keys, strict=False)]

    def on_table_created(self) -> None:
        from collective.lancedb.catalog.build import mark_table_created

        mark_table_created(self.site)

    def after_apply(
        self, backend: Any, batch: WriteBatch, result: BatchResult
    ) -> Mapping[TableName, int] | None:
        # The documents written wait for embedding; deletions and ACL
        # changes reach the chunks. Chunk failures are handled inside. The
        # chunk rows it wrote count for maintenance.
        written: Mapping[TableName, int] | None = _vectorize().after_apply(
            self.site, backend, batch, result
        )
        return written

    def after_apply_failed(
        self, error: BaseException, batch: WriteBatch, result: BatchResult
    ) -> None:
        # What after_apply would have noted for the batch is kept (the
        # documents it wrote wait for embedding again); not only a flag,
        # which a later ACL update could pass by.
        _vectorize().mark_missed(self.site, error, batch, result)

    def on_build_finished(self) -> None:
        from zope.event import notify

        from collective.lancedb.indexing.events import BuildFinished

        # The chunks are compared with the rows again, after every whole
        # build: what its end deleted (rows the catalog no longer has) may
        # not have reached them when that write's tick was aborted, and the
        # tick that ended the build again found nothing left to delete.
        # Asked in this transaction, the one that ends the build: committed
        # with it, or undone with it.
        _vectorize().request_rescan(self.site)
        notify(BuildFinished(self.site_id))

    def on_build_failed(self, reason: str) -> None:
        from collective.lancedb.catalog.build import mark_failed

        mark_failed(self.site, reason=reason, now=int(self.clock()))

    def writes_held(self) -> str | None:
        from collective.lancedb.maintenance import manifest

        return manifest.writes_held(self.site)

    def table_needs_reset(self) -> bool:
        from collective.lancedb.maintenance import manifest

        return manifest.fresh_pending(self.site)

    def on_table_reset(self) -> None:
        from collective.lancedb.maintenance import manifest

        manifest.clear_fresh_pending(self.site)

    def previous_table(self) -> TableName | None:
        # Only to check that the reset does not drop it; never searched.
        from collective.lancedb.maintenance import manifest

        return manifest.previous_table(self.site)

    def derived_tables(self) -> tuple[TableName, ...]:
        """The chunks table, for a site with a vector record (made by the
        install; the table itself may not exist yet)."""
        from collective.lancedb.backend.schema import chunks_table_name
        from collective.lancedb.vector.state import state_of

        if state_of(self.site) is None:
            return ()
        return (chunks_table_name(self.site_id),)

    def upkeep_settings(self) -> UpkeepSettings:
        """The saved settings; the built-in values where none are saved."""
        from collective.lancedb.maintenance.status import SETTINGS_PREFIX

        defaults = UpkeepSettings()
        registry = getattr(self.site, "portal_registry", None)
        if registry is None:
            return defaults
        records = registry.records

        def value(name: str, default: float) -> float:
            key = f"{SETTINGS_PREFIX}.{name}"
            return default if key not in records else records[key].value

        return UpkeepSettings(
            optimize_rows=int(value("optimize_rows", defaults.optimize_rows)),
            optimize_max_age=defaults.optimize_max_age,
            retention_seconds=float(
                value("retention_seconds", defaults.retention_seconds)
            ),
        )

    def after_commit(
        self,
        backend: Any,
        state: WriterState,
        *,
        now: float,
        lease_ok: Callable[[], bool],
        keepalive: Callable[[], AbstractContextManager[KeepAlive]],
        requested: frozenset[str] = frozenset(),
    ) -> AfterCommitResult:
        """Runs in the worker's transaction: no commit or abort here, and a
        ConflictError goes up to the worker. ``did`` when a step was done
        (the worker goes on without waiting); ``written``: the chunk rows
        written, for the worker's maintenance schedule."""
        from collective.lancedb.indexing.worker import AfterCommitResult
        from collective.lancedb.maintenance import manifest
        from collective.lancedb.maintenance import rebuild
        from collective.lancedb.maintenance import requests

        did = False
        # Each step below starts only while the lease is held: a step that
        # outlived its keepalive stops the tick, and no later step may
        # start (nor take the lease again) before the next tick's checks.
        # A request taken and not run says so.
        if manifest.columns_migratable(self.site) and lease_ok():
            # Writes are held until the table has the dates: the next tick
            # writes again once they are recorded.
            from collective.lancedb.maintenance import columns

            outcome = columns.migrate(
                self.site,
                backend,
                self.table,
                lease_ok=lease_ok,
                keepalive=keepalive,
            )
            did = outcome is True or did
        if "drop_unused" in requested:
            detail = self._drop_unused(backend, lease_ok, keepalive)
            self.record_result("drop_unused", ok=detail == requests.DONE, detail=detail)
            did = True
        # A running rebuild (writes are held for it) goes one step further
        # in every tick; a failed one waits for the administrator.
        if manifest.writes_held(self.site) == "rebuild" and lease_ok():
            progress = rebuild.advance(
                self.site,
                backend,
                state,
                now=now,
                lease_ok=lease_ok,
                keepalive=keepalive,
            )
            did = progress.progressed or did
        if "vector_rebuild" in requested:
            # The first step writes the ZODB only and is committed by the
            # worker; a later tick empties the chunks table.
            if lease_ok():
                ok, detail = _vectorize().request_rebuild(self.site)
            else:
                ok, detail = False, requests.INTERRUPTED
            self.record_result("vector_rebuild", ok=ok, detail=detail)
            did = True
        if "vector_index" in requested:
            if not lease_ok():
                self.record_result(
                    "vector_index", ok=False, detail=requests.INTERRUPTED
                )
                return AfterCommitResult(did=True)
            # After the rebuild's first step: a rebuild asked for in the same
            # tick holds the index back (no training on chunks to replace).
            detail = _vectorize().build_vector_index(
                self.site, backend, lease_ok=lease_ok, keepalive=keepalive
            )
            self.record_result("vector_index", ok=detail in _INDEX_MADE, detail=detail)
            # A long step that cannot be stopped ran: the chunks table is not
            # written after it in this pass; the next tick comes at once.
            return AfterCommitResult(did=True)
        if not lease_ok():
            return AfterCommitResult(did=did)
        # Called while writes are held too: tick itself does nothing then.
        # Unlike the rebuild above, which must be called exactly then to
        # reach its switch, embedding has nothing to do while writes are
        # held, and one check in one place is enough.
        report = _vectorize().tick(
            self.site,
            backend,
            now=now,
            clock=self.clock,
            lease_ok=lease_ok,
            keepalive=keepalive,
        )
        if report.rebuild_step is not None:
            # The rebuild's second step (the chunks table emptied, or why it
            # waits): tick returns it until it is recorded here.
            ok, detail = report.rebuild_step
            self.record_result("vector_rebuild", ok=ok, detail=detail)
        return AfterCommitResult(
            did=report.progressed or did, written=dict(report.written)
        )

    def _drop_unused(
        self,
        backend: Any,
        lease_ok: Callable[[], bool],
        keepalive: Callable[[], AbstractContextManager[KeepAlive]],
    ) -> str:
        from ZODB.POSException import ConflictError

        from collective.lancedb.maintenance import manifest
        from collective.lancedb.maintenance import requests

        if not lease_ok():
            return requests.INTERRUPTED
        try:
            with keepalive() as keep:
                for table in manifest.unused_tables(self.site, backend):
                    if not keep.may_continue():
                        return requests.INTERRUPTED
                    backend.drop_table(table)
        except ConflictError:
            raise
        except Exception as exc:
            # The type only: a message may carry paths or values.
            return type(exc).__name__
        return requests.DONE

    def take_requests(self) -> list[str]:
        from collective.lancedb.maintenance import requests

        taken = requests.take(self.site)
        if INDEX_REQUEST in taken:
            # Committed with the taking, before the index is made in a
            # later transaction: the status page shows it meanwhile.
            _vectorize().mark_index_building(self.site, now=self.clock())
        return taken

    def record_result(self, action: str, *, ok: bool, detail: str) -> None:
        from collective.lancedb.maintenance import requests

        requests.record_result(
            self.site, action, ok=ok, detail=detail, now=self.clock()
        )
        if action == INDEX_REQUEST:
            self._clear_index_mark()

    def after_lease_taken(self) -> None:
        """A mark left by a process that stopped while making the index:
        nothing makes it any more."""
        self._clear_index_mark()

    def _clear_index_mark(self) -> None:
        _vectorize().clear_index_building(self.site)


class PloneSiteSource:
    """The Plone sites directly in the application root that have an outbox."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        #: Sites left out for a newer contract, logged once each.
        self._behind: set[str] = set()

    def site_ids(self, connection: Any) -> list[str]:
        """The sites this worker works on.

        A site whose extraction contract is newer than this code's is left
        out altogether: no write, no reset, no request and no upkeep there,
        so that this code never extracts by a contract the site has left.
        A worker with the current code does the work.
        """
        from Products.CMFCore.interfaces import ISiteRoot

        app = connection.root()["Application"]
        found = []
        for obj in app.objectValues():
            if not ISiteRoot.providedBy(obj):
                continue
            outbox = get_outbox(obj)
            if outbox is None:
                continue
            site_id = site_id_of(obj)
            if contract_behind(outbox):
                if site_id not in self._behind:
                    self._behind.add(site_id)
                    logger.warning(
                        "the site %s requires extraction contract %s; this "
                        "code has %s: the site is left to a newer worker",
                        site_id,
                        outbox.required_body_contract,
                        versions.BODY_CONTRACT,
                    )
                continue
            self._behind.discard(site_id)
            found.append(site_id)
        return sorted(found)

    @contextmanager
    def open(self, connection: Any, site_id: str) -> Iterator[PloneSession]:
        from AccessControl.SecurityManagement import getSecurityManager
        from AccessControl.SecurityManagement import newSecurityManager
        from AccessControl.SecurityManagement import setSecurityManager
        from AccessControl.SpecialUsers import system
        from Testing.makerequest import makerequest
        from zope.component.hooks import getSite
        from zope.component.hooks import setSite
        from zope.globalrequest import getRequest
        from zope.globalrequest import setRequest

        app = makerequest(connection.root()["Application"])
        site = app.unrestrictedTraverse(site_id.lstrip("/"))
        outbox = get_outbox(site)
        if outbox is None:
            raise LookupError("the site has no outbox")
        if contract_behind(outbox):
            # Checked again in the snapshot every piece of work opens the
            # site in: the contract may have moved on since the list.
            from collective.lancedb.indexing.worker import SiteSkipped

            raise SiteSkipped(site_id)
        previous_site, previous_request = getSite(), getRequest()
        previous_security = getSecurityManager()
        setSite(site)
        setRequest(app.REQUEST)
        newSecurityManager(None, system)
        try:
            yield PloneSession(
                site=site,
                site_id=site_id,
                table=active_table(site),
                outbox=outbox,
                state=ensure_writer_state(site),
                clock=self.clock,
            )
        finally:
            setSecurityManager(previous_security)
            setRequest(previous_request)
            setSite(previous_site)


def bind_new_store(site: Any, db: Any, settings: Any) -> Any:
    """Bind the directory as a new store, and start the build over in every
    site with an outbox, in the caller's transaction: under a new store id
    no table's contents are trusted, and every site's tables are in the one
    directory. ``site`` is where it is called from. The one way to bind
    with ``mode="new"`` (the store module does not import Plone).

    Only in the process whose worker holds the lease: ``StoreBindRefused``
    otherwise. The lease is read, not written: it lives in the ZODB root,
    as the binding does, and taking it here would make the caller's
    transaction conflict on the root. Returns the new ``StoreBinding``.
    """
    from Products.CMFCore.interfaces import ISiteRoot
    from zope.component.hooks import getSite
    from zope.component.hooks import setSite

    from collective.lancedb.catalog.build import reset
    from collective.lancedb.indexing import lease
    from collective.lancedb.indexing.runner import current_worker
    from collective.lancedb.store import StoreBindRefused
    from collective.lancedb.store import bind_store
    from collective.lancedb.store import read_binding

    worker = current_worker()
    held = lease.read(db)
    if (
        worker is None
        or held is None
        or held.owner != worker.writer_id
        or held.until <= time.time()
    ):
        raise StoreBindRefused("lease_not_held")
    owner = worker.writer_id
    connection = site._p_jar
    if not bind_store(db, settings, mode="new", owner=owner, connection=connection):
        raise StoreBindRefused("not_bound")
    app = connection.root()["Application"]
    previous = getSite()
    try:
        for obj in app.objectValues():
            if ISiteRoot.providedBy(obj) and get_outbox(obj) is not None:
                setSite(obj)
                reset(obj)
    finally:
        setSite(previous)
    binding = read_binding(connection.root())
    assert binding is not None
    return binding


#: The modes of ``recover_store``.
RECOVERY_MODES = ("new", "adopt")
#: Why a worker does not write that binding the store again mends.
STORE_REASONS = frozenset(
    {
        "store_id_mismatch",
        "store_marker_missing",
        "store_unbound_nonempty",
        "store_marker_without_binding",
    }
)


def recover_store(site: Any, db: Any, settings: Any, *, mode: str) -> Any:
    """Bind the store again where no worker can take the lease: the
    directory was lost, or restored on its own, or a binding's
    commit failed and the process started again. Called by the
    administrator's actions ``store_rebind_new`` (``mode="new"``) and
    ``store_adopt`` (``mode="adopt"``), in a writer process's request;
    commits, and returns the new ``StoreBinding``.

    A worker whose directory does not match the record never takes the
    lease, and binding needs it. Here the lease is taken in the name of
    this process's worker, in a transaction of its own, so that the worker
    goes on writing with it once the store matches; refused while another
    process holds it. The caller's transaction is then begun again, to read
    the root after the lease's commit, and the binding (with every site's
    build started over for ``new``) is written and committed in it.

    ``StoreBindRefused`` with its reason: ``not_writer``, ``no_worker``,
    ``worker_blocked`` (the worker does not write for a reason other than
    the store's), ``store_ok`` (``adopt`` on a matching store), ``lease_held``,
    ``not_bound``, ``conflict`` (the binding's commit failed: the lease is
    kept, so pressing again in this process works; after a restart, once
    the lease expired).
    """
    import transaction
    from ZODB.POSException import ConflictError

    from collective.lancedb.config import Role
    from collective.lancedb.indexing import lease
    from collective.lancedb.indexing.runner import current_worker
    from collective.lancedb.store import StoreBindRefused
    from collective.lancedb.store import StoreCheck
    from collective.lancedb.store import bind_store
    from collective.lancedb.store import check_store
    from collective.lancedb.store import read_binding

    if mode not in RECOVERY_MODES:
        raise ValueError(f"unknown mode {mode!r}")
    if settings.role is not Role.WRITER:
        raise StoreBindRefused("not_writer")
    worker = current_worker()
    if worker is None:
        raise StoreBindRefused("no_worker")
    blocked = worker.status().blocked_reason
    if blocked is not None and blocked not in STORE_REASONS:
        # The worker cannot write for another reason (a directory it
        # cannot write, a pair out of range, ...): binding would leave
        # every site's build waiting for a worker that never writes.
        raise StoreBindRefused("worker_blocked")
    if mode == "adopt" and check_store(db, settings).check is StoreCheck.OK:
        raise StoreBindRefused("store_ok")
    # The lease first, committed on its own: the one way to hold it while
    # the store does not match. Nothing else is written yet.
    taken = lease.acquire(
        db,
        worker.writer_id,
        now=worker.clock(),
        ttl=worker.worker_settings.lease_ttl,
    )
    if taken is None:
        raise StoreBindRefused("lease_held")
    # Read again after the lease's commit: writing the root in a
    # transaction begun before it would conflict.
    transaction.abort()
    transaction.begin()
    try:
        if mode == "new":
            binding = bind_new_store(site, db, settings)
        else:
            if not bind_store(
                db,
                settings,
                mode="adopt",
                owner=worker.writer_id,
                connection=site._p_jar,
            ):
                raise StoreBindRefused("not_bound")
            binding = read_binding(site._p_jar.root())
        transaction.commit()
    except ConflictError:
        transaction.abort()
        raise StoreBindRefused("conflict") from None
    except BaseException:
        transaction.abort()
        raise
    return binding
