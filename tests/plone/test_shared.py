"""Loading the add-on opens no LanceDB connection."""

from __future__ import annotations

from typing import Any

import pytest

from collective.lancedb.backend import shared

pytestmark = pytest.mark.plone


def test_import_and_zcml_do_not_open(integration: Any) -> None:
    assert integration["portal"] is not None
    assert shared.peek_backend() is None
    assert not shared.forked_after_open()
