"""What is embedded for a site, and what is still to do.

One persistent mapping per site (in the site's annotations) holds the
state of its chunks table: whether it is complete, the contract of the
vectors in it, how far the first embedding got, and which documents were
written but are not embedded yet.

A document counts as embedded only when its uid is neither pending nor
failed. The generation of its chunks says nothing about that: an ACL
update moves the generation without any text being embedded.

Only the worker and the requests of the status page write here.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from BTrees.OOBTree import OOBTree
from persistent.mapping import PersistentMapping

from collective.lancedb.embedding.contract import EmbeddingContract
from collective.lancedb.embedding.contract import from_record
from collective.lancedb.embedding.contract import to_record
from collective.lancedb.vector.availability import ABSENT
from collective.lancedb.vector.availability import BUILDING
from collective.lancedb.vector.availability import READY

#: The key of the mapping in the site's annotations.
KEY = "collective.lancedb.vector"

#: uid -> the body version whose chunks were cut at the chunk limit.
#: Records made before this key have none until the table is built again:
#: their old count of cuts (``truncated_docs``) is not the number of
#: documents cut now.
TRUNCATED = "truncated"

_NOT_KEPT = object()


def new_record() -> PersistentMapping[str, Any]:
    """The record of a site that never had vector search."""
    return PersistentMapping(
        {
            "state": ABSENT,
            "contract": None,
            "cursor_uid": "",
            "pending": OOBTree(),
            "failed": OOBTree(),
            "reset_pending": False,
            "missed": False,
            "epoch_seen": None,
            TRUNCATED: OOBTree(),
            "after_apply_failures": 0,
            "last_error": None,
            "scanning": False,
        }
    )


def state_of(site: Any) -> VectorState | None:
    """The vector state of ``site``; None when the site has no record.

    The record is made when the add-on is installed and removed when it is
    uninstalled. Nothing else makes it: a tick or a request for a site
    without one does nothing, so that an uninstalled site stays that way.
    """
    from zope.annotation.interfaces import IAnnotations

    record = IAnnotations(site).get(KEY)
    return None if record is None else VectorState(record)


def ensure_record(site: Any) -> VectorState:
    """Make the site's record if it has none (for the add-on's install)."""
    from zope.annotation.interfaces import IAnnotations

    annotations = IAnnotations(site)
    if KEY not in annotations:
        annotations[KEY] = new_record()
    return VectorState(annotations[KEY])


def remove_record(site: Any) -> bool:
    """Remove the site's record (for the uninstall); True when there was one."""
    from zope.annotation.interfaces import IAnnotations

    annotations = IAnnotations(site)
    if KEY not in annotations:
        return False
    del annotations[KEY]
    return True


class VectorState:
    """Reads and writes one site's record.

    A value is assigned only when it changes: every assignment to the
    persistent mapping makes the transaction write it again.
    """

    def __init__(self, record: MutableMapping[str, Any]) -> None:
        self._record = record

    def _set(self, name: str, value: Any) -> None:
        if self._record[name] != value:
            self._record[name] = value

    # -- plain fields -------------------------------------------------------------

    @property
    def state(self) -> str:
        """``absent``, ``building`` or ``ready``."""
        return str(self._record["state"])

    @property
    def contract(self) -> EmbeddingContract | None:
        """What the stored vectors were made with; None when not recorded."""
        return from_record(self._record["contract"])

    @property
    def cursor_uid(self) -> str:
        """While building: the last uid the scan of the documents reached."""
        return str(self._record["cursor_uid"])

    @cursor_uid.setter
    def cursor_uid(self, value: str) -> None:
        self._set("cursor_uid", value)

    @property
    def reset_pending(self) -> bool:
        """A rebuild was accepted and the chunks table is not emptied yet."""
        return bool(self._record["reset_pending"])

    @reset_pending.setter
    def reset_pending(self, value: bool) -> None:
        self._set("reset_pending", value)

    @property
    def missed(self) -> bool:
        """The chunks must be compared with the documents once more."""
        return bool(self._record["missed"])

    @missed.setter
    def missed(self, value: bool) -> None:
        self._set("missed", value)

    @property
    def epoch_seen(self) -> int | None:
        """The epoch of the documents table when it was last looked at."""
        value = self._record["epoch_seen"]
        return None if value is None else int(value)

    @property
    def truncated_docs(self) -> int | None:
        """How many documents have chunks cut at the chunk limit now; None
        for a record made before they were kept, until the table is built
        again."""
        found = self._record.get(TRUNCATED)
        return None if found is None else len(found)

    def truncated_uids(self) -> list[str]:
        """The uids counted by ``truncated_docs``."""
        return list(self._record.get(TRUNCATED, {}).keys())

    @property
    def keeps_truncated(self) -> bool:
        """Whether the record keeps the documents cut (see TRUNCATED)."""
        return self._record.get(TRUNCATED) is not None

    @property
    def after_apply_failures(self) -> int:
        """Writes to the chunks table that failed beside a keyword write."""
        return int(self._record["after_apply_failures"])

    @property
    def last_error(self) -> str | None:
        """The type name of the last such failure."""
        value = self._record["last_error"]
        return None if value is None else str(value)

    @property
    def scanning(self) -> bool:
        """Whether the scan of the documents is under way: while the table
        is filled (``building``), or while a table that answers is compared
        with the documents (``ready``)."""
        return self.state == BUILDING or bool(self._record.get("scanning", False))

    # -- documents not embedded yet -----------------------------------------------

    @property
    def pending(self) -> OOBTree:
        """uid -> failed attempts, for documents written and not embedded."""
        return self._record["pending"]

    @property
    def failed(self) -> OOBTree:
        """uid -> (the step that failed, the body version and contract
        number of the documents row that failed), for documents that are
        given up. Records written before the numbers hold the step alone."""
        return self._record["failed"]

    def failed_numbers(self, uid: str) -> tuple[Any, Any] | None:
        """The (body_version, body_contract) of the row that failed; None
        when ``uid`` is not given up."""
        value = self.failed.get(uid)
        if value is None:
            return None
        if isinstance(value, str):
            return (None, None)
        return (value[1], value[2])

    def is_unreflected(self, uid: str) -> bool:
        """Whether the chunks of ``uid`` do not stand for its present body."""
        return uid in self.pending or uid in self.failed

    def add_pending(self, uid: str) -> None:
        """A body was written: embed it, with a fresh count of attempts."""
        if uid in self.failed:
            del self.failed[uid]
        if self.pending.get(uid) != 0:
            self.pending[uid] = 0

    def embedded(self, uid: str, *, truncated: bool, body_version: Any) -> None:
        """The body ``body_version`` of ``uid`` is in the chunks table, cut
        at the chunk limit or not."""
        for tree in (self.pending, self.failed):
            if uid in tree:
                del tree[uid]
        self.note_cut(uid, truncated=truncated, body_version=body_version)

    def drop(self, uid: str) -> None:
        """The document is gone: nothing is left to embed."""
        for tree in (self.pending, self.failed):
            if uid in tree:
                del tree[uid]
        self.chunks_removed(uid)

    def chunks_removed(self, uid: str) -> None:
        """The chunks of ``uid`` are gone from the table."""
        found = self._record.get(TRUNCATED)
        if found is not None and uid in found:
            del found[uid]

    def cut_body(self, uid: str, body_version: Any) -> bool:
        """Whether ``uid`` is kept as cut for the body ``body_version``."""
        found = self._record.get(TRUNCATED)
        if found is None:
            return False
        kept = found.get(uid, _NOT_KEPT)
        return kept is not _NOT_KEPT and kept == body_version

    def truncated_between(self, after: str, through: str | None) -> list[str]:
        """The uids kept as cut after ``after`` up to ``through`` (to the end
        when None)."""
        found = self._record.get(TRUNCATED)
        if found is None:
            return []
        return list(found.keys(min=after or None, max=through, excludemin=bool(after)))

    def note_cut(self, uid: str, *, truncated: bool, body_version: Any) -> None:
        """The chunks of the body ``body_version`` of ``uid`` are cut, or
        not; written only when that differs from what is kept."""
        if not truncated:
            self.chunks_removed(uid)
            return
        found = self._record.get(TRUNCATED)
        if found is not None and found.get(uid, _NOT_KEPT) != body_version:
            found[uid] = body_version

    def note_failure(
        self,
        uid: str,
        stage: str,
        *,
        limit: int,
        numbers: tuple[Any, Any] = (None, None),
    ) -> bool:
        """Count a failed attempt; True when the uid was given up.

        After ``limit`` attempts the uid moves from pending to failed, where
        it stays until a new body is written, a retry is asked for, or the
        comparison finds a row of another body (``numbers`` are those of
        the row that failed).
        """
        attempts = int(self.pending.get(uid, 0)) + 1
        if attempts >= limit:
            if uid in self.pending:
                del self.pending[uid]
            self.failed[uid] = (stage, numbers[0], numbers[1])
            return True
        self.pending[uid] = attempts
        return False

    def retry_failed(self) -> int:
        """Make every given-up uid pending again; returns how many."""
        uids = list(self.failed)
        for uid in uids:
            self.add_pending(uid)
        return len(uids)

    @property
    def index_building_since(self) -> float | None:
        """When the worker took a request to make the vector index that
        has no result yet; None otherwise."""
        found = self._record.get("index_building_since")
        return None if found is None else float(found)

    def mark_index_building(self, now: float) -> None:
        self._record["index_building_since"] = now

    def clear_index_building(self) -> None:
        if self._record.get("index_building_since") is not None:
            self._record["index_building_since"] = None

    # -- the life of the chunks table -----------------------------------------------

    def start_building(self, contract: EmbeddingContract, *, epoch: int | None) -> None:
        """The chunks table exists and is being filled from the first uid."""
        self._set("contract", to_record(contract))
        self._set("state", BUILDING)
        self._set("cursor_uid", "")
        self._set("epoch_seen", epoch)
        self._set_scanning(False)
        self._clear_truncated()

    def finish_building(self) -> None:
        """The scan reached the last document: the table may answer."""
        self._set("state", READY)
        self._set("cursor_uid", "")
        self._set_scanning(False)

    def schedule_reset(self) -> None:
        """A rebuild was accepted: the table is to be emptied and filled again.

        Only the record changes here. Nothing is known about the vectors
        any more, and what was pending or failed will be embedded anyway.
        """
        self._set("state", BUILDING)
        self._set("contract", None)
        self._set("cursor_uid", "")
        self._set_scanning(False)
        self._set("reset_pending", True)
        self.missed = False
        for tree in (self.pending, self.failed):
            if len(tree):
                tree.clear()
        self._clear_truncated()

    def _clear_truncated(self) -> None:
        """The table is to be filled from nothing: no document is cut yet,
        and a record without the uids starts keeping them."""
        found = self._record.get(TRUNCATED)
        if found is None:
            self._record[TRUNCATED] = OOBTree()
            # The old count of cuts, which is not the number cut now.
            self._record.pop("truncated_docs", None)
        elif len(found):
            found.clear()

    def finish_reset(self, contract: EmbeddingContract, *, epoch: int | None) -> None:
        """The table was emptied: it is filled from the first uid."""
        self.start_building(contract, epoch=epoch)
        self._set("reset_pending", False)

    def see_epoch(self, epoch: int | None) -> bool:
        """Note the epoch of the documents table; True when it changed.

        The writer raises the epoch when the documents table goes back to
        older rows (the host stopped before the last writes reached the
        disk, or a rebuild was rolled back). Writes to the chunks table may
        be lost with them, or the chunks may now be newer than the rows:
        the chunks are compared with the documents again. This is the only
        signal for that; whoever puts a table back raises the writer's
        epoch and calls nothing here.
        """
        seen = self._record["epoch_seen"]
        if epoch == seen:
            return False
        self._record["epoch_seen"] = epoch
        if seen is None:
            # The first look is not a change.
            return False
        self.missed = True
        return True

    def restart_if_missed(self) -> bool:
        """Start the scan over when a comparison is due; True when it did.

        A table that answers keeps answering while it is compared: chunks
        of an older body are told apart by their body version.
        Pending and failed uids stay as they are.
        """
        if not self.missed or self.state == ABSENT:
            return False
        if self.state == READY:
            self._set_scanning(True)
        self._set("cursor_uid", "")
        self.missed = False
        return True

    def _set_scanning(self, value: bool) -> None:
        if bool(self._record.get("scanning", False)) != value:
            self._record["scanning"] = value

    def chunk_write_failed(self, error: str) -> None:
        """A write to the chunks table failed beside a keyword write."""
        self.count_failure(error)
        self.missed = True

    def count_failure(self, error: str) -> None:
        self._record["after_apply_failures"] = self.after_apply_failures + 1
        self._set("last_error", error)
