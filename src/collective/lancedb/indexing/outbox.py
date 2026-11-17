"""The outbox: which documents to index again, recorded with the edit.

The index queue processor adds work in the same ZODB transaction as the
change itself, so work exists exactly when the change was committed. A
record holds a uid and a kind of work only, never text or ACL values.

The generation of a job is the id of the transaction that recorded it. It
is known only after the commit, so the worker reads it when it claims the
job, from the record's serial. A record that survives a tick (a retry) is
rewritten, which changes its serial, so its generation is first pinned in
the record.

Claiming only reads. Claiming, writing to LanceDB and completing happen in
one ZODB transaction; if it aborts, the outbox is as it was and the next
tick writes the same generations again.

The class path of ``Outbox`` is stored in the database: do not move this
module. Records are PersistentMappings of built-in types only.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from typing import Any
from typing import Final
from typing import Literal

from BTrees.Length import Length
from BTrees.OOBTree import OOBTree
from persistent import Persistent
from persistent.mapping import PersistentMapping
from ZODB.utils import z64

from collective.lancedb.generation import tid_to_generation

JobKind = Literal["upsert", "delete", "security_update"]

KINDS: Final = ("upsert", "delete", "security_update")

#: Deletions and ACL changes go first: they shorten the time a document can
#: be found by someone who may no longer see it.
PRIORITY: Final[dict[str, int]] = {"delete": 1, "security_update": 1, "upsert": 2}

#: The annotation key of the outbox on a site.
OUTBOX_KEY = "collective.lancedb.outbox"

#: Back-off of a failed job, in microseconds: 1 s doubling up to 600 s.
RETRY_BASE = 1_000_000
RETRY_MAX = 600_000_000

DEFAULT_MAX_ATTEMPTS = 5

#: ``last_error`` holds an exception type name, nothing from the document.
_ERROR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,79}$")

_LAST = "\uffff"


class UncommittedJob(RuntimeError):
    """A job was read before the transaction that recorded it committed."""


def new_job_id() -> str:
    """The id of a new job (a function, so tests can control the order)."""
    return uuid.uuid4().hex


def merge_kinds(kinds: Collection[str]) -> JobKind:
    """Fold the kinds of work for one uid into one.

    Any upsert wins, so text is never dropped for a later ACL change. A
    deletion with an ACL change becomes an upsert: the worker reads the
    object as it is now and writes a tombstone if it is gone. The order of
    the work does not matter.
    """
    found = set(kinds)
    if not found:
        raise ValueError("there is no work to merge")
    unknown = found - set(KINDS)
    if unknown:
        raise ValueError(f"unknown kinds of work: {sorted(unknown)}")
    if found == {"delete"}:
        return "delete"
    if found == {"security_update"}:
        return "security_update"
    return "upsert"


@dataclass(frozen=True)
class Work:
    """The folded work for one uid."""

    uid: str
    kind: JobKind
    #: The largest generation of the jobs.
    generation: str
    job_ids: tuple[str, ...]
    #: The largest number of attempts of the jobs.
    attempts: int


@dataclass(frozen=True)
class OutboxStats:
    pending: int
    dead: int
    #: created_at (microseconds) of the oldest pending job seen in the scan.
    oldest_pending_created_at: int | None
    #: True when the scan stopped at its limit.
    capped: bool


class Outbox(Persistent):
    """The work of one site."""

    def __init__(self) -> None:
        #: job_id -> record
        self.jobs = OOBTree()
        #: (priority, available_at, job_id) -> uid
        self.pending = OOBTree()
        #: (uid, job_id) -> None
        self.by_uid = OOBTree()
        #: job_id -> uid
        self.dead = OOBTree()
        #: Number of pending jobs; Length resolves concurrent changes.
        self.pending_count = Length()
        #: The job that builds the whole index, when one runs.
        self.build: PersistentMapping | None = None

    # -- adding work (the processor) -------------------------------------------

    def add(self, uid: str, kind: JobKind, *, now: int) -> str:
        """Record work for ``uid`` and return its job id."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind of work: {kind!r}")
        if not uid:
            raise ValueError("uid must not be empty")
        job_id = new_job_id()
        self.jobs[job_id] = PersistentMapping(
            {
                "uid": uid,
                "kind": kind,
                "created_at": now,
                "available_at": now,
                "attempts": 0,
                "generation": None,
                "last_error": None,
            }
        )
        self.pending[(PRIORITY[kind], now, job_id)] = uid
        self.by_uid[(uid, job_id)] = None
        self.pending_count.change(1)
        return job_id

    def absorb(self, job_id: str, kind: JobKind) -> bool:
        """Fold ``kind`` into the pending job ``job_id``.

        False if the job is gone (a savepoint was rolled back): the caller
        adds new work instead.
        """
        record = self.jobs.get(job_id)
        if record is None or job_id in self.dead:
            return False
        merged = merge_kinds({record["kind"], kind})
        if merged != record["kind"]:
            old = (PRIORITY[record["kind"]], record["available_at"], job_id)
            uid = self.pending.pop(old)
            record["kind"] = merged
            self.pending[(PRIORITY[merged], record["available_at"], job_id)] = uid
        return True

    # -- claiming and finishing (the worker) -----------------------------------

    def _generation(self, record: Any) -> str:
        pinned = record["generation"]  # reading also loads a ghost record
        if pinned is not None:
            return str(pinned)
        serial = record._p_serial
        if serial is None or serial == z64:
            raise UncommittedJob("a job was claimed before its transaction committed")
        return tid_to_generation(serial)

    def _jobs_of(self, uid: str) -> list[str]:
        return [
            job_id for _uid, job_id in self.by_uid.keys(min=(uid, ""), max=(uid, _LAST))
        ]

    def claim(self, limit: int, *, now: int) -> list[Work]:
        """Up to ``limit`` uids of available work, deletions and ACL changes
        first. All jobs of a chosen uid are folded, including those still
        waiting. Nothing is changed."""
        works: list[Work] = []
        chosen: set[str] = set()
        for priority in sorted(set(PRIORITY.values())):
            if len(works) >= limit:
                break
            for _key, uid in self.pending.items(
                min=(priority, 0, ""), max=(priority, now, _LAST)
            ):
                if uid in chosen:
                    continue
                chosen.add(uid)
                works.append(self._fold(uid))
                if len(works) >= limit:
                    break
        return works

    def _fold(self, uid: str) -> Work:
        job_ids = self._jobs_of(uid)
        records = [self.jobs[job_id] for job_id in job_ids]
        return Work(
            uid=uid,
            kind=merge_kinds([record["kind"] for record in records]),
            generation=max(self._generation(record) for record in records),
            job_ids=tuple(job_ids),
            attempts=max(record["attempts"] for record in records),
        )

    def _forget(self, job_id: str) -> None:
        record = self.jobs.pop(job_id, None)
        if record is None:
            return
        key = (PRIORITY[record["kind"]], record["available_at"], job_id)
        if self.pending.pop(key, None) is not None:
            self.pending_count.change(-1)
        self.by_uid.pop((record["uid"], job_id), None)

    def complete(self, work: Work) -> None:
        """The work was written: remove its jobs."""
        for job_id in work.job_ids:
            self._forget(job_id)

    def retry(self, work: Work, *, now: int, error: str, max_attempts: int) -> bool:
        """The work failed: keep one job to try again later.

        Returns False when the job reached ``max_attempts`` and became dead.
        """
        if not _ERROR_NAME.match(error):
            raise ValueError("error must be the name of an exception type")
        keep = next(
            job_id
            for job_id in work.job_ids
            if self._generation(self.jobs[job_id]) == work.generation
        )
        for job_id in work.job_ids:
            if job_id != keep:
                self._forget(job_id)
        record = self.jobs[keep]
        self.pending.pop((PRIORITY[record["kind"]], record["available_at"], keep))
        attempts = work.attempts + 1
        # The record is rewritten below, which changes its serial: pin the
        # generation first.
        record["generation"] = work.generation
        record["kind"] = work.kind
        record["attempts"] = attempts
        record["last_error"] = error
        if attempts >= max_attempts:
            self.by_uid.pop((work.uid, keep), None)
            self.pending_count.change(-1)
            self.dead[keep] = work.uid
            return False
        record["available_at"] = now + min(RETRY_BASE * 2 ** (attempts - 1), RETRY_MAX)
        self.pending[(PRIORITY[work.kind], record["available_at"], keep)] = work.uid
        return True

    def requeue_dead(self, *, now: int, limit: int) -> int:
        """Return up to ``limit`` dead jobs to the queue."""
        job_ids = list(islice(self.dead.keys(), limit))
        for job_id in job_ids:
            uid = self.dead.pop(job_id)
            record = self.jobs[job_id]
            record["attempts"] = 0
            record["available_at"] = now
            self.pending[(PRIORITY[record["kind"]], now, job_id)] = uid
            self.by_uid[(uid, job_id)] = None
            self.pending_count.change(1)
        return len(job_ids)

    def requeue(self, uids: Iterable[str], kind: JobKind, *, now: int) -> int:
        """Add ``kind`` work for each uid (writing documents again)."""
        count = 0
        for uid in uids:
            self.add(uid, kind, now=now)
            count += 1
        return count

    def stats(self, *, limit: int = 1000) -> OutboxStats:
        oldest: int | None = None
        capped = False
        for scanned, (_priority, _available, job_id) in enumerate(self.pending.keys()):
            if scanned >= limit:
                capped = True
                break
            created = self.jobs[job_id]["created_at"]
            if oldest is None or created < oldest:
                oldest = created
        return OutboxStats(
            pending=self.pending_count(),
            dead=len(self.dead),
            oldest_pending_created_at=oldest,
            capped=capped,
        )


def get_outbox(site: Any) -> Outbox | None:
    """The outbox of ``site``, or None if the add-on is not installed there."""
    from zope.annotation.interfaces import IAnnotations

    outbox = IAnnotations(site).get(OUTBOX_KEY)
    return outbox if isinstance(outbox, Outbox) else None


def ensure_outbox(site: Any) -> Outbox:
    """Create the outbox at install time.

    Creating it with the structure in place, before any edit, avoids two
    first edits creating it at once and conflicting.
    """
    from zope.annotation.interfaces import IAnnotations

    annotations = IAnnotations(site)
    outbox = annotations.get(OUTBOX_KEY)
    if not isinstance(outbox, Outbox):
        outbox = Outbox()
        annotations[OUTBOX_KEY] = outbox
    return outbox
