"""A wrong number of embedding threads stops the start-up (spec 09 4.3),
like a misspelt role: a typing mistake must not quietly turn vector search
off. Not set (or blank) is not a mistake: vector search just does not run.
"""

from __future__ import annotations

import pytest
from tests.unit.test_runner import Event
from tests.unit.test_runner import StubWorker
from tests.unit.test_runner import clean  # noqa: F401
from tests.unit.test_runner import settings

from collective.lancedb.config import ConfigurationError
from collective.lancedb.config import Role
from collective.lancedb.config import use_settings
from collective.lancedb.embedding.provider import THREADS_ENV
from collective.lancedb.indexing import runner


# "\uff12" is a full-width 2.
@pytest.mark.parametrize("value", ["0", "-1", "+2", "2.0", "\uff12", "two", " 2 x"])
@pytest.mark.parametrize("role", [Role.WRITER, Role.READER])
def test_wrong_thread_count_stops_the_start_up(
    value: str, role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(THREADS_ENV, value)
    with use_settings(settings(role)), pytest.raises(ConfigurationError) as caught:
        runner.on_database_opened(Event())
    assert THREADS_ENV in str(caught.value)
    assert runner._db is None
    assert StubWorker.started == 0


@pytest.mark.parametrize("value", [None, "", "   ", "1", "8", " 4 "])
def test_unset_or_valid_thread_count_starts(
    value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is None:
        monkeypatch.delenv(THREADS_ENV, raising=False)
    else:
        monkeypatch.setenv(THREADS_ENV, value)
    with use_settings(settings(Role.WRITER)):
        runner.on_database_opened(Event())
    assert runner._db is Event.database
