"""The worker and fork, with a real LanceDB directory (spec 02, 5.5): a
child of a process that opened LanceDB starts no worker; a child forked
before anything opened it starts its own."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.lancedb

_SCRIPT = """
import json, os, sys
from pathlib import Path
from collective.lancedb.backend import shared
from collective.lancedb.config import Role, Settings, use_settings
from collective.lancedb.indexing import runner

class StubWorker:
    def __init__(self, db, sites, settings):
        pass
    def start(self):
        pass

runner.IndexWorker = StubWorker
directory, mode = Path(sys.argv[1]), sys.argv[2]
settings = Settings(role=Role.WRITER, uri=directory / "db", client_home=directory)
with use_settings(settings):
    if mode == "after-open":
        shared.get_backend({})  # this process opened LanceDB
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(reader)
        worker = runner.start_worker(object())
        os.write(writer, json.dumps({"worker": worker is not None}).encode())
        os._exit(0)
    os.close(writer)
    os.waitpid(pid, 0)
    print(os.read(reader, 4096).decode())
"""


def child_starts_a_worker(tmp_path: Path, mode: str) -> bool:
    # A fresh interpreter: this test process has used LanceDB already.
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(tmp_path), mode],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    (line,) = [line for line in done.stdout.splitlines() if line.startswith("{")]
    started: bool = json.loads(line)["worker"]
    return started


def test_no_worker_in_a_child_of_a_process_that_opened_lancedb(
    tmp_path: Path,
) -> None:
    assert not child_starts_a_worker(tmp_path, "after-open")


def test_child_forked_before_open_starts_its_own_worker(tmp_path: Path) -> None:
    assert child_starts_a_worker(tmp_path, "before-open")
