"""Which LanceDB directory belongs to this ZODB, and whether to write to it.

A marker file in the directory holds a store id; the ZODB root records the
same id with the directory's path. A writer compares the two before it
takes the lease, so that a process pointed at the wrong directory (another
host's empty disk, a forgotten mount, a stale copy) does not become the
writer and leave the real index behind.

Without ``COLLECTIVE_LANCEDB_URI``, the directory recorded in the ZODB is
used, so several clients on one host share one directory without naming
it. Before anything is recorded, ``<client home>/lancedb`` is used.

This module imports neither Plone nor lancedb.
"""

from __future__ import annotations

import enum
import errno
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import transaction
from persistent.mapping import PersistentMapping
from ZODB.POSException import ConflictError

from collective.lancedb.backend.errors import BackendUnavailable
from collective.lancedb.config import DEFAULT_DIRECTORY_NAME
from collective.lancedb.config import Settings

MARKER_NAME = "collective.lancedb.store.json"
STORE_KEY = "collective.lancedb.store"
MARKER_FORMAT = 1

#: File systems a writer refuses: they may be mounted by other hosts.
NETWORK_FILESYSTEMS = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "smbfs",
        "ceph",
        "glusterfs",
        "lustre",
        "gpfs",
        "beegfs",
        "afs",
        "9p",
        "fuse.sshfs",
        "fuse.s3fs",
        "fuse.gcsfuse",
        "fuse.blobfuse",
        "fuse.rclone",
        "fuse.glusterfs",
    }
)

MOUNTINFO = Path("/proc/self/mountinfo")


class StoreMisconfigured(BackendUnavailable):
    """The directory does not match the store recorded in the ZODB."""


class StoreCheck(enum.Enum):
    OK = "ok"
    #: Nothing recorded, the directory is empty or missing: bind it.
    UNBOUND_EMPTY = "store_unbound_empty"
    #: Nothing recorded, but the directory holds tables.
    UNBOUND_NONEMPTY = "store_unbound_nonempty"
    #: Nothing recorded, but the directory has a marker (another ZODB's?).
    MARKER_WITHOUT_BINDING = "store_marker_without_binding"
    #: Recorded, but the directory has no marker.
    MARKER_MISSING = "store_marker_missing"
    #: Recorded with another id than the marker's.
    ID_MISMATCH = "store_id_mismatch"


@dataclass(frozen=True)
class StoreBinding:
    store_id: str
    path: Path
    #: Always None: host names are not used to identify the writer yet.
    host_id: str | None
    bound_at: str
    lancedb: str | None
    pylance: str | None


@dataclass(frozen=True)
class StoreReport:
    check: StoreCheck
    directory: Path
    binding_path: Path | None
    marker_present: bool
    #: The file system type as read from mountinfo; None if it could not be read.
    filesystem: str | None


# -- the two records ------------------------------------------------------------


def read_binding(root: Mapping[str, Any]) -> StoreBinding | None:
    record = root.get(STORE_KEY)
    if record is None:
        return None
    return StoreBinding(
        store_id=str(record["store_id"]),
        path=Path(record["path"]),
        host_id=record.get("host_id"),
        bound_at=str(record.get("bound_at", "")),
        lancedb=record.get("lancedb"),
        pylance=record.get("pylance"),
    )


def read_marker(directory: Path) -> str | None:
    """The store id in the directory's marker, or None."""
    try:
        data = json.loads((directory / MARKER_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    store_id = data.get("store_id") if isinstance(data, dict) else None
    return str(store_id) if store_id else None


def write_marker(directory: Path, store_id: str) -> None:
    """Write the marker durably: a temporary file, fsync, rename, fsync of
    the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "store_id": store_id,
            "created": datetime.now(tz=UTC).isoformat(),
            "format": MARKER_FORMAT,
        }
    )
    temporary = directory / f".{MARKER_NAME}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / MARKER_NAME)
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _has_tables(directory: Path) -> bool:
    try:
        return any(entry.name.endswith(".lance") for entry in directory.iterdir())
    except OSError:
        return False


# -- choosing the directory -------------------------------------------------------


def choose_uri(root: Mapping[str, Any], settings: Settings) -> Path:
    """The directory to use, without checking it."""
    if settings.uri is not None:
        return settings.uri
    binding = read_binding(root)
    if binding is not None:
        return binding.path
    return settings.client_home / DEFAULT_DIRECTORY_NAME


def classify(binding: StoreBinding | None, directory: Path) -> StoreCheck:
    marker = read_marker(directory)
    if binding is None:
        if marker is not None:
            return StoreCheck.MARKER_WITHOUT_BINDING
        return (
            StoreCheck.UNBOUND_NONEMPTY
            if _has_tables(directory)
            else StoreCheck.UNBOUND_EMPTY
        )
    if marker is None:
        return StoreCheck.MARKER_MISSING
    return StoreCheck.OK if marker == binding.store_id else StoreCheck.ID_MISMATCH


def resolve_uri(root: Mapping[str, Any], settings: Settings) -> Path:
    """The directory to use; ``StoreMisconfigured`` if it does not match the
    store recorded in the ZODB. Nothing recorded: no check."""
    directory = choose_uri(root, settings)
    binding = read_binding(root)
    if binding is None:
        return directory
    check = classify(binding, directory)
    if check is not StoreCheck.OK:
        raise StoreMisconfigured(
            f"the LanceDB directory does not match the recorded store ({check.value})"
        )
    return directory


def check_store(db: Any, settings: Settings) -> StoreReport:
    """Compare the marker of the chosen directory with the ZODB record."""
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    try:
        root = connection.root()
        directory = choose_uri(root, settings)
        binding = read_binding(root)
        return StoreReport(
            check=classify(binding, directory),
            directory=directory,
            binding_path=binding.path if binding else None,
            marker_present=read_marker(directory) is not None,
            filesystem=filesystem_type(directory),
        )
    finally:
        manager.abort()
        connection.close()


# -- binding -------------------------------------------------------------------------


def _versions() -> tuple[str | None, str | None]:
    from importlib import metadata

    found: list[str | None] = []
    for name in ("lancedb", "pylance"):
        try:
            found.append(metadata.version(name))
        except metadata.PackageNotFoundError:
            found.append(None)
    return found[0], found[1]


class StoreBindRefused(RuntimeError):
    """The store was not bound; ``reason`` says why (a fixed name, shown on
    the status page)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def bind_store(
    db: Any,
    settings: Settings,
    *,
    mode: str,
    owner: str,
    connection: Any = None,
) -> bool:
    """Record the chosen directory as this ZODB's store.

    ``auto``: only when nothing is recorded and the directory is empty (the
    first writer of a new site). ``adopt``: keep the directory's contents,
    recording the marker's id (or a new one). ``new``: a new id; the tables'
    contents can no longer be trusted. This module does not restart the
    builds: ``new`` is used through ``indexing.plone.bind_new_store`` only.

    Only the holder of the lease (``owner``) binds. Returns False when the
    binding was not made (not allowed, or lost to a concurrent commit).
    With ``connection``, the record is written in the caller's transaction
    and not committed here.
    """
    from collective.lancedb.indexing import lease

    if mode not in ("auto", "adopt", "new"):
        raise ValueError(f"unknown mode {mode!r}")
    held = lease.read(db)
    if held is None or held.owner != owner:
        return False
    if connection is not None:
        return _write_binding(connection.root(), settings, mode) is not None
    manager = transaction.TransactionManager()
    own = db.open(transaction_manager=manager)
    written: tuple[Path, bool] | None = None
    try:
        written = _write_binding(own.root(), settings, mode)
        if written is None:
            return False
        manager.commit()
        return True
    except ConflictError:
        manager.abort()
        if written is not None and written[1]:
            # Another process bound the store meanwhile: take back the marker
            # this call created.
            (written[0] / MARKER_NAME).unlink(missing_ok=True)
        return False
    finally:
        manager.abort()
        own.close()


def _write_binding(
    root: Any, settings: Settings, mode: str
) -> tuple[Path, bool] | None:
    """Write the marker and the ZODB record (not committed). Returns the
    directory and whether the marker file is new; None when not allowed."""
    directory = choose_uri(root, settings)
    check = classify(read_binding(root), directory)
    if mode == "auto" and check is not StoreCheck.UNBOUND_EMPTY:
        return None
    marker = read_marker(directory)
    if mode == "adopt" and marker is not None:
        store_id = marker
    else:
        store_id = uuid.uuid4().hex
        write_marker(directory, store_id)
    lancedb_version, pylance_version = _versions()
    root[STORE_KEY] = PersistentMapping(
        {
            "store_id": store_id,
            "path": str(directory),
            "host_id": None,
            "bound_at": datetime.now(tz=UTC).isoformat(),
            "lancedb": lancedb_version,
            "pylance": pylance_version,
        }
    )
    return directory, marker is None


# -- the file system ----------------------------------------------------------------


def _unescape(field: str) -> str:
    # mountinfo writes space, tab, newline and backslash as \ooo.
    out = []
    index = 0
    while index < len(field):
        if field[index] == "\\" and field[index + 1 : index + 4].isdigit():
            out.append(chr(int(field[index + 1 : index + 4], 8)))
            index += 4
        else:
            out.append(field[index])
            index += 1
    return "".join(out)


def filesystem_type(path: Path, *, mountinfo: Path = MOUNTINFO) -> str | None:
    """The type of the file system that holds ``path``, from mountinfo.

    A missing path is looked up through its nearest existing parent, after
    resolving symbolic links; the longest mount point wins, and of equal
    ones the later line. None when mountinfo cannot be read.
    """
    try:
        lines = mountinfo.read_text("utf-8").splitlines()
    except OSError:
        return None
    target = Path(os.path.realpath(path))
    while not target.exists() and target != target.parent:
        target = target.parent
    best: tuple[int, str] | None = None
    for line in lines:
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        fields = before.split()
        if len(fields) < 5 or not after.split():
            continue
        mount_point = Path(_unescape(fields[4]))
        fstype = after.split()[0]
        if target == mount_point or mount_point in target.parents:
            length = len(mount_point.parts)
            if best is None or length >= best[0]:
                best = (length, fstype)
    return best[1] if best else None


def is_network_filesystem(fstype: str | None) -> bool:
    return fstype in NETWORK_FILESYSTEMS


def probe_writable(path: Path) -> bool:
    """Whether a file can be created and removed in ``path`` (created if
    missing)."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return False
    return True


_REFUSED = (errno.EACCES, errno.EPERM, errno.EROFS)
_REFUSED_TEXT = ("read-only file system", "permission denied")


def is_write_refused(exc: BaseException) -> bool:
    """Whether a failed write was refused by the file system (permissions,
    a read-only mount), looking through the causes of ``exc``."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in _REFUSED:
            return True
        if any(text in str(current).lower() for text in _REFUSED_TEXT):
            return True
        current = current.__cause__ or current.__context__
    return False
