from __future__ import annotations

import errno
from pathlib import Path
from typing import Any

import pytest
import transaction

from collective.lancedb.config import Role
from collective.lancedb.config import Settings
from collective.lancedb.indexing.lease import acquire
from collective.lancedb.store import MARKER_NAME
from collective.lancedb.store import STORE_KEY
from collective.lancedb.store import StoreCheck
from collective.lancedb.store import StoreMisconfigured
from collective.lancedb.store import bind_store
from collective.lancedb.store import check_store
from collective.lancedb.store import choose_uri
from collective.lancedb.store import filesystem_type
from collective.lancedb.store import is_network_filesystem
from collective.lancedb.store import is_write_refused
from collective.lancedb.store import probe_writable
from collective.lancedb.store import read_marker
from collective.lancedb.store import resolve_uri
from collective.lancedb.store import write_marker

T0 = 1_800_000_000.0


def settings(home: Path, uri: Path | None = None) -> Settings:
    return Settings(role=Role.WRITER, uri=uri, client_home=home)


def record(db: Any, store_id: str, path: Path) -> None:
    manager = transaction.TransactionManager()
    connection = db.open(transaction_manager=manager)
    connection.root()[STORE_KEY] = {"store_id": store_id, "path": str(path)}
    manager.commit()
    connection.close()


def root_of(db: Any) -> Any:
    return db.open().root()


@pytest.mark.parametrize(
    ("bound", "marker", "tables", "check"),
    [
        ("id-1", "id-1", False, StoreCheck.OK),
        (None, None, False, StoreCheck.UNBOUND_EMPTY),
        (None, None, True, StoreCheck.UNBOUND_NONEMPTY),
        (None, "id-1", False, StoreCheck.MARKER_WITHOUT_BINDING),
        ("id-1", None, False, StoreCheck.MARKER_MISSING),
        ("id-1", "id-2", False, StoreCheck.ID_MISMATCH),
    ],
)
def test_check_store_table(
    file_db: Any,
    tmp_path: Path,
    bound: str | None,
    marker: str | None,
    tables: bool,
    check: StoreCheck,
) -> None:
    directory = tmp_path / "lancedb"
    directory.mkdir()
    if marker:
        write_marker(directory, marker)
    if tables:
        (directory / "documents__x.lance").mkdir()
    if bound:
        record(file_db, bound, directory)
    report = check_store(file_db, settings(tmp_path / "home", directory))
    assert report.check is check
    assert report.marker_present is (marker is not None)


def test_unbound_default_is_client_home(file_db: Any, tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert choose_uri(root_of(file_db), settings(home)) == home / "lancedb"
    assert resolve_uri(root_of(file_db), settings(home)) == home / "lancedb"


def test_recorded_path_is_used_without_uri(file_db: Any, tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    write_marker(directory, "id-1")
    record(file_db, "id-1", directory)
    assert resolve_uri(root_of(file_db), settings(tmp_path / "home")) == directory


def test_recorded_store_must_match_the_marker(file_db: Any, tmp_path: Path) -> None:
    record(file_db, "id-1", tmp_path / "shared")
    with pytest.raises(StoreMisconfigured):
        resolve_uri(root_of(file_db), settings(tmp_path / "home"))
    other = tmp_path / "other"
    write_marker(other, "id-2")
    with pytest.raises(StoreMisconfigured):
        resolve_uri(root_of(file_db), settings(tmp_path / "home", other))


def test_auto_bind_only_on_empty_directory(file_db: Any, tmp_path: Path) -> None:
    acquire(file_db, "w", now=T0, ttl=60)
    directory = tmp_path / "lancedb"
    (directory / "documents__x.lance").mkdir(parents=True)
    assert not bind_store(
        file_db, settings(tmp_path, directory), mode="auto", owner="w"
    )
    empty = tmp_path / "empty"
    assert bind_store(file_db, settings(tmp_path, empty), mode="auto", owner="w")
    assert check_store(file_db, settings(tmp_path, empty)).check is StoreCheck.OK
    assert read_marker(empty) is not None


def test_only_the_lease_holder_binds(file_db: Any, tmp_path: Path) -> None:
    directory = tmp_path / "lancedb"
    assert not bind_store(
        file_db, settings(tmp_path, directory), mode="auto", owner="w"
    )
    acquire(file_db, "other", now=T0, ttl=60)
    assert not bind_store(
        file_db, settings(tmp_path, directory), mode="auto", owner="w"
    )
    assert not directory.exists()


def test_bind_conflict_removes_own_marker(
    file_db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ZODB.POSException import ConflictError

    acquire(file_db, "w", now=T0, ttl=60)
    directory = tmp_path / "lancedb"

    def lose(self: Any) -> None:
        raise ConflictError()

    monkeypatch.setattr(transaction.TransactionManager, "commit", lose)
    assert not bind_store(
        file_db, settings(tmp_path, directory), mode="auto", owner="w"
    )
    assert not (directory / MARKER_NAME).exists()


def test_adopt_keeps_the_marker_and_tables(file_db: Any, tmp_path: Path) -> None:
    acquire(file_db, "w", now=T0, ttl=60)
    directory = tmp_path / "lancedb"
    write_marker(directory, "id-old")
    (directory / "documents__x.lance").mkdir()
    assert bind_store(file_db, settings(tmp_path, directory), mode="adopt", owner="w")
    assert read_marker(directory) == "id-old"
    assert (directory / "documents__x.lance").is_dir()
    assert check_store(file_db, settings(tmp_path, directory)).check is StoreCheck.OK


def test_new_writes_a_new_id_and_does_not_touch_builds(
    file_db: Any, tmp_path: Path
) -> None:
    from collective.lancedb.indexing.outbox import Outbox

    manager = transaction.TransactionManager()
    connection = file_db.open(transaction_manager=manager)
    connection.root()["outbox"] = Outbox()
    manager.commit()
    connection.close()
    acquire(file_db, "w", now=T0, ttl=60)
    directory = tmp_path / "lancedb"
    write_marker(directory, "id-old")
    assert bind_store(file_db, settings(tmp_path, directory), mode="new", owner="w")
    assert read_marker(directory) not in (None, "id-old")
    assert check_store(file_db, settings(tmp_path, directory)).check is StoreCheck.OK
    # Restarting the builds is the Plone side's (indexing.plone.bind_new_store).
    assert root_of(file_db)["outbox"].build_progress() is None


def mountinfo(tmp_path: Path, *, local_data: bool = True) -> Path:
    """A synthetic mountinfo whose mount points are real directories."""
    base = tmp_path.resolve()
    for name in ("data/local", "with space"):
        (base / name).mkdir(parents=True, exist_ok=True)
    spaced = str(base / "with space").replace(" ", "\\040")
    lines = [
        "22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw",
        f"40 22 0:45 / {base}/data rw,relatime shared:2 - nfs4 server:/export rw",
        f"41 40 259:3 / {base}/data/local rw,relatime shared:3 - xfs /dev/sdb1 rw",
        f"42 22 0:46 / {spaced} rw - cifs //host/share rw",
    ]
    if local_data:
        lines.append(f"43 22 0:47 / {base}/data rw - ext4 /dev/sdc1 rw")
    info = tmp_path / "mountinfo"
    info.write_text("\n".join(lines) + "\n")
    return info


def test_filesystem_type_parses_mountinfo(tmp_path: Path) -> None:
    info = mountinfo(tmp_path)
    base = tmp_path.resolve()
    assert filesystem_type(Path("/"), mountinfo=info) == "ext4"
    # Equal mount points: the later line wins.
    assert filesystem_type(base / "data", mountinfo=info) == "ext4"
    # Longest mount point; a missing path is looked up through its parent.
    assert filesystem_type(base / "data/local/db/x", mountinfo=info) == "xfs"
    # Escaped spaces in mount points.
    assert filesystem_type(base / "with space/db", mountinfo=info) == "cifs"


def test_symlinks_are_resolved(tmp_path: Path) -> None:
    info = mountinfo(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(tmp_path.resolve() / "with space")
    assert filesystem_type(link / "db", mountinfo=info) == "cifs"


def test_network_filesystem_blocks_writer(tmp_path: Path) -> None:
    info = mountinfo(tmp_path, local_data=False)
    base = tmp_path.resolve()
    assert is_network_filesystem(filesystem_type(base / "data/db", mountinfo=info))
    assert not is_network_filesystem(
        filesystem_type(base / "data/local/db", mountinfo=info)
    )


def test_missing_mountinfo_is_reported_not_blocking(tmp_path: Path) -> None:
    assert filesystem_type(tmp_path, mountinfo=tmp_path / "absent") is None
    assert not is_network_filesystem(None)


def test_probe_writable_false_on_read_only_directory(tmp_path: Path) -> None:
    import os

    assert probe_writable(tmp_path / "new")
    assert list((tmp_path / "new").iterdir()) == []
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as a user that ignores permissions")
        assert not probe_writable(locked)
    finally:
        locked.chmod(0o700)


def test_is_write_refused_looks_through_causes() -> None:
    from collective.lancedb.backend.errors import BackendError

    try:
        try:
            raise OSError(errno.EROFS, "Read-only file system")
        except OSError as inner:
            raise BackendError("write failed (OSError)") from inner
    except BackendError as outer:
        assert is_write_refused(outer)
    assert is_write_refused(
        RuntimeError("lance error: Permission denied (os error 13)")
    )
    assert not is_write_refused(RuntimeError("Retryable commit conflict"))


@pytest.mark.parametrize(
    ("bound", "explicit", "marker_at", "expected"),
    [
        # Nothing recorded: the explicit path, or the client home; no check.
        (False, True, None, "explicit"),
        (False, False, None, "home"),
        # Recorded: the explicit path, whose marker must be the store's.
        (True, True, "explicit", "explicit"),
        (True, True, "recorded", StoreMisconfigured),
        # Recorded, nothing explicit: the recorded path, checked the same way.
        (True, False, "recorded", "recorded"),
        (True, False, None, StoreMisconfigured),
    ],
)
def test_resolve_uri_table(
    file_db: Any,
    tmp_path: Path,
    bound: bool,
    explicit: bool,
    marker_at: str | None,
    expected: Any,
) -> None:
    paths = {
        "explicit": tmp_path / "explicit",
        "recorded": tmp_path / "recorded",
        "home": tmp_path / "home" / "lancedb",
    }
    if marker_at is not None:
        write_marker(paths[marker_at], "id-1")
    if bound:
        record(file_db, "id-1", paths["recorded"])
    chosen = settings(tmp_path / "home", paths["explicit"] if explicit else None)
    if expected is StoreMisconfigured:
        with pytest.raises(StoreMisconfigured):
            resolve_uri(root_of(file_db), chosen)
    else:
        assert resolve_uri(root_of(file_db), chosen) == paths[expected]
