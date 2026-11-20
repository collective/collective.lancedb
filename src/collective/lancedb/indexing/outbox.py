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

The worker's tick never adds or removes keys of the trees edits add to
(``jobs``, ``pending``, ``by_uid``): it only changes fields of the job
records, which are objects of their own. BTrees cannot resolve a change
that removes the first key of a bucket against another change to the same
bucket, and a tick that removed the keys it processed would collide with
every edit committed meanwhile. Finished keys stay in the trees, ``claim``
skips them, and ``sweep`` removes them in a separate short transaction
that backs off when it collides. A record's state only moves forward
(``pending`` to ``done`` or ``dead``), so removing a finished key never
loses work, whether or not a conflict is resolved.

The class path of ``Outbox`` is stored in the database: do not move this
module. Records are PersistentMappings of built-in types only.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Any
from typing import Final
from typing import Literal

from BTrees.Length import Length
from BTrees.OLBTree import OLBTree
from BTrees.OOBTree import OOBTree
from persistent import Persistent
from persistent.mapping import PersistentMapping
from ZODB.utils import z64

from collective.lancedb.generation import tid_to_generation
from collective.lancedb.indexing.versions import BODY_CONTRACT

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

#: ``claim`` stops after skipping this many finished keys (the sweep has to
#: catch up first).
CLAIM_SKIP_MAX = 2000

#: ``claim`` stops after skipping this many records still waiting for their
#: retry, so a run of failing documents does not make every tick read the
#: whole queue.
CLAIM_WAIT_SKIP_MAX = 2000

PENDING = "pending"
DONE = "done"
DEAD = "dead"

#: Work that writes a document's text (as opposed to only its ACL).
BODY_KINDS = frozenset({"upsert", "delete"})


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
class BuildProgress:
    started_at: int
    #: uids the cursor passed.
    done: int
    #: Of those, uids that could not be read and became ordinary jobs.
    failed: int
    #: Why the build cannot go on (it is stopped); None while it runs.
    error: str | None
    #: Started as a restart: the rows' text is not trusted until it ends.
    restart: bool


#: The most build retries moved into ordinary jobs in one transaction.
FLUSH_MAX = 200


def merge_build_page(
    works: Sequence[Work], page: Sequence[str], build_generation: str
) -> tuple[list[Work], list[str]]:
    """Join a page of the build cursor with the regular work of a tick.

    A uid in both is written once: its work becomes an upsert (a filter
    update would not write the text, and a missing row would drop the
    document from the build) with the larger generation. Returns the works
    and the page's uids that have no work.
    """
    in_page = set(page)
    merged = []
    for work in works:
        if work.uid in in_page:
            merged.append(
                Work(
                    uid=work.uid,
                    kind="upsert",
                    generation=max(work.generation, build_generation),
                    job_ids=work.job_ids,
                    attempts=work.attempts,
                )
            )
        else:
            merged.append(work)
    taken = {work.uid for work in works}
    return merged, [uid for uid in page if uid not in taken]


@dataclass(frozen=True)
class SweepResult:
    #: Jobs whose keys (and, when done, record) were removed.
    removed: int
    scanned: int
    #: More keys may be left to look at.
    more: bool


def settle_kind(
    kind: JobKind, *, body_unsettled: bool, rows_untrusted: bool, after_takeover: bool
) -> JobKind:
    """Whether an ACL-only change may be written as a filter update.

    A filter update can widen the ACL of a row; it is safe only when the
    row's text is known to be the object's current text. When body work
    has not succeeded for the uid, while a restarted build runs, or just
    after a lease takeover, the change is written as an upsert instead.
    """
    if kind == "security_update" and (
        body_unsettled or rows_untrusted or after_takeover
    ):
        return "upsert"
    return kind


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

    #: When the rows were put back to older text (a rollback, spec 08-F2):
    #: none of them is trusted until a whole build started afterwards ends.
    #: A class attribute, so that outboxes stored before it read None.
    rows_distrusted_at: int | None = None
    #: One more for each distrust: told apart even at the same time value.
    rows_distrust_serial: int = 0
    #: uid -> the current body version (spec 11). None on an outbox made
    #: before the versions existed.
    body_versions: OLBTree | None = None
    #: The site's extraction contract number; raised by upgrade steps only.
    required_body_contract: int = BODY_CONTRACT
    #: Reconciliation (spec 11 4.9.1): the last catalog uid of the pass
    #: under way (None between passes), and the pass's figures.
    reconcile_cursor: str | None = None
    reconcile_started_at: float | None = None
    reconcile_ended_at: float | None = None
    reconcile_seen: int = 0
    reconcile_queued_in_pass: int = 0
    reconcile_cut_in_pass: int = 0
    reconcile_last_pass: dict[str, Any] | None = None

    def __init__(self) -> None:
        #: job_id -> record
        self.jobs = OOBTree()
        #: (priority, time, job_id) -> uid. Keys of finished jobs stay until
        #: the sweep removes them.
        self.pending = OOBTree()
        #: (uid, job_id) -> None
        self.by_uid = OOBTree()
        #: job_id -> uid (written by the worker only)
        self.dead = OOBTree()
        #: uid -> job_id of its dead body work (written by the worker only)
        self.dead_by_uid = OOBTree()
        #: Number of pending jobs; Length resolves concurrent changes.
        self.pending_count = Length()
        #: The job that builds the whole index, when one runs.
        self.build: PersistentMapping | None = None
        self.body_versions = OLBTree()
        self.required_body_contract = BODY_CONTRACT

    # -- adding work (edits, and outside the tick) ------------------------------

    def add(self, uid: str, kind: JobKind, *, now: int) -> str:
        """Record work for ``uid`` and return its job id."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind of work: {kind!r}")
        if not uid:
            raise ValueError("uid must not be empty")
        job_id = new_job_id()
        key = (PRIORITY[kind], now, job_id)
        self.jobs[job_id] = PersistentMapping(
            {
                "uid": uid,
                "kind": kind,
                "created_at": now,
                "available_at": now,
                "attempts": 0,
                "generation": None,
                "last_error": None,
                "state": PENDING,
                # The key is rebuilt from the record (priority, created_at,
                # job id), so the sweep finds it even after other keys of the
                # record went.
                "key_priority": PRIORITY[kind],
            }
        )
        self.pending[key] = uid
        self.by_uid[(uid, job_id)] = None
        self.pending_count.change(1)
        return job_id

    def absorb(self, job_id: str, kind: JobKind) -> bool:
        """Fold ``kind`` into the pending job ``job_id`` (same transaction as
        its ``add``). False if the job is gone or no longer pending."""
        record = self.jobs.get(job_id)
        if record is None or record["state"] != PENDING:
            return False
        merged = merge_kinds({record["kind"], kind})
        if merged != record["kind"]:
            # Still inside the edit's transaction: moving the key is an
            # edit's change to the tree, like the add.
            uid = self.pending.pop(_key(job_id, record))
            record["kind"] = merged
            record["key_priority"] = PRIORITY[merged]
            self.pending[_key(job_id, record)] = uid
        return True

    # -- the tick (fields of records only) ----------------------------------------

    def _generation(self, record: Any) -> str:
        pinned = record["generation"]  # reading also loads a ghost record
        if pinned is not None:
            return str(pinned)
        serial = record._p_serial
        if serial is None or serial == z64:
            raise UncommittedJob("a job was claimed before its transaction committed")
        return tid_to_generation(serial)

    def _records_of(self, uid: str) -> list[tuple[str, Any]]:
        """The pending records of ``uid``."""
        found = []
        for _uid, job_id in self.by_uid.keys(min=(uid, ""), max=(uid, _LAST)):
            record = self.jobs.get(job_id)
            if record is not None and record["state"] == PENDING:
                found.append((job_id, record))
        return found

    def claim(
        self, limit: int, *, now: int, after_takeover: bool = False
    ) -> list[Work]:
        """Up to ``limit`` uids of available work, deletions and ACL changes
        first. Finished keys are skipped (and remembered for the sweep in
        ``last_scan``). All pending jobs of a chosen uid are folded,
        including those still waiting. Nothing is changed."""
        works: list[Work] = []
        chosen: set[str] = set()
        skipped: list[tuple[int, int, str]] = []
        waiting = 0
        untrusted = self.rows_untrusted()
        for priority in sorted(set(PRIORITY.values())):
            if (
                len(works) >= limit
                or len(skipped) >= CLAIM_SKIP_MAX
                or waiting >= CLAIM_WAIT_SKIP_MAX
            ):
                break
            # A key's time is never after its record's available_at, so keys
            # after now hold nothing available.
            for key, uid in self.pending.items(
                min=(priority, 0, ""), max=(priority, now, _LAST)
            ):
                record = self.jobs.get(key[2])
                if record is None or record["state"] != PENDING:
                    skipped.append(key)
                    if len(skipped) >= CLAIM_SKIP_MAX:
                        break
                    continue
                if record["available_at"] > now:
                    # Waiting for a retry: look further back for work that
                    # can be taken now.
                    waiting += 1
                    if waiting >= CLAIM_WAIT_SKIP_MAX:
                        break
                    continue
                if uid in chosen:
                    continue
                chosen.add(uid)
                works.append(self._fold(uid, untrusted, after_takeover))
                if len(works) >= limit:
                    break
        self._v_last_scan = skipped
        return works

    @property
    def last_scan(self) -> list[tuple[int, int, str]]:
        """Finished keys the last ``claim`` of this object skipped."""
        return list(getattr(self, "_v_last_scan", []))

    def _fold(self, uid: str, untrusted: bool, after_takeover: bool) -> Work:
        records = self._records_of(uid)
        kind = settle_kind(
            merge_kinds([record["kind"] for _, record in records]),
            body_unsettled=uid in self.dead_by_uid,
            rows_untrusted=untrusted,
            after_takeover=after_takeover,
        )
        return Work(
            uid=uid,
            kind=kind,
            generation=max(self._generation(record) for _, record in records),
            job_ids=tuple(job_id for job_id, _ in records),
            attempts=max(record["attempts"] for _, record in records),
        )

    def keys_of(self, work: Work) -> list[tuple[int, int, str]]:
        """The tree keys of ``work``'s jobs (for the sweep)."""
        return [
            _key(job_id, self.jobs[job_id])
            for job_id in work.job_ids
            if job_id in self.jobs
        ]

    def _finish(self, job_id: str) -> None:
        record = self.jobs.get(job_id)
        if record is not None and record["state"] == PENDING:
            record["state"] = DONE
            self.pending_count.change(-1)

    def complete(self, work: Work) -> None:
        """The work was written: mark its jobs done.

        Body work that succeeded also settles the uid's dead body work.
        """
        for job_id in work.job_ids:
            self._finish(job_id)
        if work.kind in BODY_KINDS:
            self.body_written(work.uid)

    def body_written(self, uid: str) -> None:
        """The uid's text was written: its dead body work is settled."""
        dead_id = self.dead_by_uid.pop(uid, None)
        if dead_id is not None:
            self.dead.pop(dead_id, None)
            record = self.jobs.get(dead_id)
            if record is not None:
                record["state"] = DONE

    def retry(self, work: Work, *, now: int, error: str, max_attempts: int) -> bool:
        """The work failed: keep one job to try again later.

        Only record fields change; the key stays where it is. Returns False
        when the job reached ``max_attempts`` and became dead.
        """
        if not _ERROR_NAME.match(error):
            raise ValueError("error must be the name of an exception type")
        generations = {
            job_id: self._generation(self.jobs[job_id]) for job_id in work.job_ids
        }
        # The job with the work's generation, or else the newest one: work
        # merged with the build carries the build's generation, which no job
        # has. The kept job is pinned to the work's generation below.
        matching = [j for j, g in generations.items() if g == work.generation]
        keep = (
            matching[0] if matching else max(generations, key=generations.__getitem__)
        )
        for job_id in work.job_ids:
            if job_id != keep:
                self._finish(job_id)
        record = self.jobs[keep]
        attempts = work.attempts + 1
        # The record is rewritten, which changes its serial: pin the
        # generation first.
        record["generation"] = work.generation
        record["kind"] = work.kind
        record["attempts"] = attempts
        record["last_error"] = error
        if attempts >= max_attempts:
            record["state"] = DEAD
            self.pending_count.change(-1)
            self.dead[keep] = work.uid
            if work.kind in BODY_KINDS:
                previous = self.dead_by_uid.get(work.uid)
                if previous is not None and previous != keep:
                    self.dead.pop(previous, None)
                    if previous in self.jobs:
                        self.jobs[previous]["state"] = DONE
                self.dead_by_uid[work.uid] = keep
            return False
        record["available_at"] = now + min(RETRY_BASE * 2 ** (attempts - 1), RETRY_MAX)
        return True

    # -- outside the tick -------------------------------------------------------------

    def requeue_dead(self, *, now: int, limit: int) -> int:
        """Return up to ``limit`` dead jobs to the queue, as new jobs (a
        finished record never becomes pending again)."""
        job_ids = list(islice(self.dead.keys(), limit))
        for job_id in job_ids:
            uid = self.dead.pop(job_id)
            record = self.jobs[job_id]
            if self.dead_by_uid.get(uid) == job_id:
                del self.dead_by_uid[uid]
            record["state"] = DONE
            self.add(uid, record["kind"], now=now)
        return len(job_ids)

    def requeue(self, uids: Iterable[str], kind: JobKind, *, now: int) -> int:
        """Add ``kind`` work for each uid (writing documents again)."""
        count = 0
        for uid in uids:
            self.add(uid, kind, now=now)
            count += 1
        return count

    def sweep(
        self, *, limit: int, keys: Sequence[tuple[int, int, str]] | None = None
    ) -> SweepResult:
        """Remove what finished jobs leave behind. Run in a short transaction
        of its own; when it collides, abort and try later.

        Done jobs lose their keys and their record; dead jobs lose their keys
        only (their record stays for the status and the W1 rule). Each
        record's state is read again here: pending work is never touched.

        With ``keys`` (right after a tick), only the jobs of those keys.
        Without, a round over the ``jobs`` tree in job id order, ``limit``
        records at a time, from where the last round of this process
        stopped (from the start after a restart). Walking the records, not
        the keys, reaches done records whose keys were removed earlier.
        """
        if keys is not None:
            job_ids = [key[2] for key in list(keys)[:limit]]
            more = len(keys) > limit
        else:
            start = getattr(self, "_v_sweep_from", None)
            job_ids = list(
                islice(
                    self.jobs.keys(min=start, excludemin=True)
                    if start is not None
                    else self.jobs.keys(),
                    limit,
                )
            )
            more = len(job_ids) == limit
            self._v_sweep_from = job_ids[-1] if more else None
        removed = 0
        for job_id in job_ids:
            record = self.jobs.get(job_id)
            if record is None or record["state"] == PENDING:
                continue
            dropped = self._drop_keys(job_id, record)
            if record["state"] == DONE:
                del self.jobs[job_id]
                dropped += 1
            removed += bool(dropped)
        return SweepResult(removed=removed, scanned=len(job_ids), more=more)

    def _drop_keys(self, job_id: str, record: Any) -> int:
        dropped = 0
        if self.pending.pop(_key(job_id, record), None) is not None:
            dropped += 1
        if self.by_uid.pop((record["uid"], job_id), _MISSING) is not _MISSING:
            dropped += 1
        return dropped

    def count_states(self, *, limit: int | None = None) -> dict[str, int]:
        """Records per state (to check ``pending_count`` and for status)."""
        counts = {PENDING: 0, DONE: 0, DEAD: 0}
        for number, record in enumerate(self.jobs.values()):
            if limit is not None and number >= limit:
                break
            counts[record["state"]] += 1
        return counts

    # -- the build of the whole index ------------------------------------------------

    def request_build(self, *, now: int, restart: bool = False) -> bool:
        """Start building the whole index; False when one already runs.

        A build stopped by an error starts again from the beginning.
        ``restart`` starts over even a running build and marks its rows as
        not trusted until it ends. The record is always made anew, so the
        build's generation is the transaction that starts it.
        """
        current = self.build
        running = current is not None and current.get("error") is None
        if running and not restart:
            return False
        keep_restart = bool(current is not None and current.get("restart"))
        self.build = PersistentMapping(
            {
                "generation": None,
                "cursor": None,
                "started_at": now,
                "done": 0,
                "failed": 0,
                "error": None,
                "restart": restart or (current is not None and keep_restart),
                "retry_uids": (),
                # The distrust this build was asked under: only its end, with
                # the same distrust still in place, trusts the rows again.
                # Decided by order, never by the clocks of the hosts.
                "distrust_seen": (
                    self.rows_distrust_serial
                    if self.rows_distrusted_at is not None
                    else None
                ),
            }
        )
        return True

    def build_progress(self) -> BuildProgress | None:
        build = self.build
        if build is None:
            return None
        return BuildProgress(
            started_at=build["started_at"],
            done=build["done"],
            failed=build["failed"],
            error=build["error"],
            restart=bool(build["restart"]),
        )

    def build_generation(self) -> str | None:
        """The generation the build writes with, once its record committed.

        None while the record was made or rewritten in this transaction: the
        cursor does not move until a later tick reads the committed one.
        """
        build = self.build
        if build is None:
            return None
        pinned = build["generation"]  # reading also loads a ghost record
        if pinned is not None:
            return str(pinned)
        serial = build._p_serial
        if serial is None or serial == z64 or build._p_changed:
            return None
        return tid_to_generation(serial)

    def build_cursor(self) -> str | None:
        return None if self.build is None else self.build["cursor"]

    def advance_build(
        self,
        *,
        generation: str,
        cursor: str | None,
        done: int,
        failed: Sequence[str] = (),
    ) -> None:
        """Move the cursor (in the tick). ``failed`` uids could not be read;
        they wait in the record until the sweep makes them jobs."""
        build = self.build
        if build is None:
            raise ValueError("no build runs")
        build["generation"] = generation
        if cursor is not None:
            build["cursor"] = cursor
        build["done"] += done
        if failed:
            build["failed"] += len(failed)
            build["retry_uids"] = (*build["retry_uids"], *failed)

    def build_retries_pending(self) -> bool:
        return self.build is not None and bool(self.build["retry_uids"])

    def flush_build_retries(self, *, now: int) -> int:
        """Make up to ``FLUSH_MAX`` failed build uids ordinary upserts, in the
        sweep's transaction (adding jobs and removing them from the record
        happen together)."""
        build = self.build
        if build is None or not build["retry_uids"]:
            return 0
        uids = tuple(build["retry_uids"])
        moved, left = uids[:FLUSH_MAX], uids[FLUSH_MAX:]
        for uid in moved:
            self.add(uid, "upsert", now=now)
        build["retry_uids"] = left
        return len(moved)

    def finish_build(self) -> None:
        build = self.build
        seen = None if build is None else build.get("distrust_seen")
        if (
            seen is not None
            and self.rows_distrusted_at is not None
            and seen == self.rows_distrust_serial
        ):
            # A whole build asked after the rows were distrusted, and not
            # distrusted again since, wrote every document's current text:
            # they are trusted again.
            self.rows_distrusted_at = None
        self.build = None

    def distrust_rows(self, *, now: int) -> None:
        """No row's text is trusted from now on (a rollback put the rows
        back): ACL changes are written with the text, and no text is shown,
        until a whole build started afterwards ends. A failed build, or the
        chunks of vector search being checked again, do not end it."""
        self.rows_distrusted_at = now
        self.rows_distrust_serial += 1

    def fail_build(self, reason: str) -> None:
        """Stop the build; it starts again with ``request_build``."""
        if self.build is not None:
            self.build["error"] = reason

    # -- reading (any process; writes nothing) -------------------------------

    def has_pending_work(self, uid: str) -> bool:
        """Whether ``uid`` has work waiting (also for a retry)."""
        return bool(self._records_of(uid))

    def body_unsettled(self, uids: Iterable[str]) -> frozenset[str]:
        """The uids whose text work has not succeeded: dead body work, or
        pending upserts or deletes (also those waiting to be retried)."""
        unsettled = set()
        for uid in uids:
            if uid in self.dead_by_uid or any(
                record["kind"] in BODY_KINDS for _, record in self._records_of(uid)
            ):
                unsettled.add(uid)
        return frozenset(unsettled)

    def rows_untrusted(self) -> bool:
        """Whether the rows' text cannot be trusted: a restarted build runs,
        or the rows were put back to older text (``distrust_rows``)."""
        if self.rows_distrusted_at is not None:
            return True
        build = self.build
        return build is not None and bool(build.get("restart"))

    def stats(self, *, limit: int = 1000) -> OutboxStats:
        oldest: int | None = None
        capped = False
        for scanned, key in enumerate(self.pending.keys()):
            if scanned >= limit:
                capped = True
                break
            record = self.jobs.get(key[2])
            if record is None or record["state"] != PENDING:
                continue
            created = record["created_at"]
            if oldest is None or created < oldest:
                oldest = created
        return OutboxStats(
            pending=self.pending_count(),
            dead=len(self.dead),
            oldest_pending_created_at=oldest,
            capped=capped,
        )


def _key(job_id: str, record: Any) -> tuple[int, int, str]:
    """The ``pending`` key of a record: its priority, the time it was added
    (never changed) and its job id."""
    return (record["key_priority"], record["created_at"], job_id)


_MISSING = object()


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
