from __future__ import annotations

import pytest

from collective.lancedb.backend.schema import DOCUMENTS_SCHEMA
from collective.lancedb.backend.schema import FILTER_COLUMN_NAMES
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_key


def test_table_key_differs_for_paths_that_sanitize_alike() -> None:
    assert table_key("/a-b") != table_key("/a_b")
    assert table_key("/a-b").startswith("a_b_")
    assert table_key("/a_b").startswith("a_b_")


def test_table_name_of_non_fixed_point_site_id() -> None:
    # A site id that the sanitizing changes, so that passing the raw id
    # where the table name is expected cannot go unnoticed.
    name = documents_table_name("/sites/My-Site")
    assert name.startswith("documents__sites_my_site_")
    assert len(name.rsplit("_", 1)[-1]) == 8
    assert name != "documents__/sites/My-Site"


def test_table_key_is_short_and_has_no_edge_underscores() -> None:
    key = table_key("/" + "x-" * 60)
    readable, digest = key.rsplit("_", 1)
    assert len(readable) <= 40
    assert not readable.startswith("_")
    assert not readable.endswith("_")
    assert len(digest) == 8


def test_table_key_of_a_site_id_without_letters() -> None:
    assert len(table_key("/")) == 8


def test_empty_site_id_is_rejected() -> None:
    with pytest.raises(ValueError):
        table_key("")


def test_filter_column_names_are_schema_columns() -> None:
    names = set(DOCUMENTS_SCHEMA.names)
    assert set(FILTER_COLUMN_NAMES) <= names
    assert not {"title", "description", "body"} & set(FILTER_COLUMN_NAMES)


def test_index_plan_columns_are_schema_columns() -> None:
    assert {spec.column for spec in INDEX_PLAN} <= set(DOCUMENTS_SCHEMA.names)
