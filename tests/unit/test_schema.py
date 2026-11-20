from __future__ import annotations

import pytest

from collective.lancedb.backend.schema import DERIVED_COLUMNS
from collective.lancedb.backend.schema import DOCUMENTS_SCHEMA
from collective.lancedb.backend.schema import FILTER_COLUMN_NAMES
from collective.lancedb.backend.schema import INDEX_PLAN
from collective.lancedb.backend.schema import SCHEMA_VERSION
from collective.lancedb.backend.schema import documents_table_name
from collective.lancedb.backend.schema import table_key
from collective.lancedb.backend.schema import table_schema
from collective.lancedb.text.normalize import normalize_for_match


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
    assert {spec.column for spec in INDEX_PLAN} <= set(table_schema().names)


def test_schema_version_counts_the_derived_columns() -> None:
    assert SCHEMA_VERSION == "documents-3"


def test_derived_columns_are_normalized_copies() -> None:
    assert {name: column.source for name, column in DERIVED_COLUMNS.items()} == {
        "title_icu": "title",
        "description_icu": "description",
        "body_icu": "body",
        "title_ng": "title",
        "description_ng": "description",
    }
    for column in DERIVED_COLUMNS.values():
        assert column.compute("  Stra\u00dfe  \uff21 ") == normalize_for_match(
            "Stra\u00dfe \uff21"
        )
        assert column.compute(None) is None
    assert table_schema().names[: len(DOCUMENTS_SCHEMA)] == DOCUMENTS_SCHEMA.names
    assert all(table_schema().field(name).nullable for name in DERIVED_COLUMNS)


ICU = {
    "base_tokenizer": "icu",
    "max_token_length": 255,
    "lower_case": True,
    "ascii_folding": True,
    "with_position": True,
    "stem": False,
    "remove_stop_words": False,
}
NGRAM = {
    "base_tokenizer": "ngram",
    "ngram_min_length": 2,
    "ngram_max_length": 3,
    "prefix_only": False,
    "lower_case": True,
    "ascii_folding": True,
    "with_position": True,
    "stem": False,
    "remove_stop_words": False,
}


def test_index_plan_has_the_full_text_indexes() -> None:
    fts = {spec.column: dict(spec.options) for spec in INDEX_PLAN if spec.kind == "FTS"}
    assert fts == {
        "title_icu": ICU,
        "description_icu": ICU,
        "body_icu": ICU,
        "title_ng": NGRAM,
        "description_ng": NGRAM,
    }
    # The scalar indexes come first, as before.
    assert [spec.kind for spec in INDEX_PLAN[:2]] == ["BTREE", "LABEL_LIST"]


def test_table_names_by_number() -> None:
    from collective.lancedb.backend.schema import documents_table_name
    from collective.lancedb.backend.schema import documents_table_seq

    first = documents_table_name("/plone")
    assert documents_table_name("/plone", 1) == first
    assert documents_table_name("/plone", 2) == f"{first}__t2"
    assert documents_table_name("/plone", 12) == f"{first}__t12"
    for bad in (0, -1, True, 1.0):
        with pytest.raises(ValueError):
            documents_table_name("/plone", bad)  # type: ignore[arg-type]
    assert documents_table_seq(first, "/plone") == 1
    assert documents_table_seq(f"{first}__t12", "/plone") == 12
    for other in (
        f"{first}__t1",
        f"{first}__t0",
        f"{first}__t02",
        f"{first}__t2x",
        f"{first}x",
        f"{first}__t",
        documents_table_name("/plone2"),
        documents_table_name("/plone2", 3),
    ):
        assert documents_table_seq(other, "/plone") is None, other
