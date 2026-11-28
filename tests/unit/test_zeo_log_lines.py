"""The ZEO tests read the writers' logs while the writers append to them.

A line the writer is still writing has no newline yet: it is not read, so
that a loaded machine cannot fail a test with a half line. Complete lines
are read as before.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.zeo.test_two_writers import Cluster


def cluster(tmp_path: Path) -> Cluster:
    return Cluster(("127.0.0.1", 0), tmp_path, tmp_path, {}, 3.0)


def test_a_line_being_written_is_not_read(tmp_path: Path) -> None:
    complete = [
        {"t": 1.0, "holds": True, "lease": {"acquired_at": 0.5, "until": 3.5}},
        {"t": 1.1, "event": "scan_start"},
    ]
    text = "".join(json.dumps(line) + "\n" for line in complete)
    # Cut in the middle of the next line, as a reader may see it.
    text += json.dumps({"t": 1.2, "holds": True, "lease": {"until": 3.6}})[:40]
    (tmp_path / "a.jsonl").write_text(text)
    assert cluster(tmp_path).lines("a") == complete


def test_complete_lines_are_all_read(tmp_path: Path) -> None:
    complete = [{"t": 1.0, "holds": False}, {"t": 1.1, "holds": True}]
    text = "".join(json.dumps(line) + "\n" for line in complete)
    (tmp_path / "a.jsonl").write_text(text)
    found = cluster(tmp_path)
    assert found.lines("a") == complete
    assert found.holding("a") == [1.1]


def test_no_log_yet(tmp_path: Path) -> None:
    assert cluster(tmp_path).lines("a") == []
