"""Which reindex is body work: decided fail closed (spec 11 4.1, E0).

Only names known to touch nothing but the filter columns, and the object's
workflow variables, leave the body alone. A name that the standard text
indexers read is body work even when a workflow variable has that name.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from ZODB.POSException import ConflictError

from collective.lancedb.indexing.processor import BODY_INPUT_NAMES
from collective.lancedb.indexing.processor import kind_for


def workflow(*names: str) -> Callable[[], frozenset[str]]:
    return lambda: frozenset(names)


def never() -> frozenset[str]:
    raise AssertionError("the workflow variables were read without need")


def failing() -> frozenset[str]:
    raise RuntimeError("no workflow tool")


def test_all_indexes_is_body_work() -> None:
    assert kind_for(None, never) == "upsert"
    assert kind_for([], never) == "upsert"


def test_a_body_input_name_is_body_work() -> None:
    for name in sorted(BODY_INPUT_NAMES):
        assert kind_for([name], never) == "upsert", name


def test_filter_names_only_are_an_acl_update_without_the_workflow() -> None:
    assert kind_for(["allowedRolesAndUsers"], never) == "security_update"
    assert kind_for(["effective", "expires"], never) == "security_update"


def test_workflow_variables_leave_the_body_alone() -> None:
    assert kind_for(["review_state"], workflow("review_state")) is None
    assert (
        kind_for(["review_state", "allowedRolesAndUsers"], workflow("review_state"))
        == "security_update"
    )


def test_an_unknown_name_is_body_work() -> None:
    assert kind_for(["getObjPositionInParent"], workflow("review_state")) == "upsert"
    assert kind_for(["Subject"], workflow("review_state")) == "upsert"
    assert (
        kind_for(["review_state", "sortable_title"], workflow("review_state"))
        == "upsert"
    )


def test_an_unknown_name_beside_a_filter_name_is_body_work() -> None:
    assert (
        kind_for(["allowedRolesAndUsers", "getObjPositionInParent"], workflow())
        == "upsert"
    )


def test_a_body_input_wins_over_a_workflow_variable_of_that_name() -> None:
    assert kind_for(["Subject"], workflow("Subject")) == "upsert"
    assert kind_for(["getRemoteUrl"], workflow("getRemoteUrl")) == "upsert"


def test_unreadable_workflow_variables_are_unknown_names() -> None:
    assert kind_for(["review_state"], failing) == "upsert"
    # A filter-only reindex does not need them.
    assert kind_for(["allowedRolesAndUsers"], failing) == "security_update"


def test_a_conflict_while_reading_the_workflow_goes_up() -> None:
    def conflict() -> frozenset[str]:
        raise ConflictError()

    with pytest.raises(ConflictError):
        kind_for(["review_state"], conflict)


def test_the_body_inputs_are_those_of_the_standard_text_indexers() -> None:
    # plone.app.contenttypes indexers: SearchableText and its variants, and
    # getRemoteUrl, which reads the same input as the link's text. Read the
    # indexers again when Plone is upgraded and change this set with them.
    assert (
        frozenset(
            {
                "SearchableText",
                "Title",
                "Description",
                "Subject",
                "id",
                "getId",
                "title",
                "description",
                "text",
                "file",
                "remoteUrl",
                "getRemoteUrl",
            }
        )
        == BODY_INPUT_NAMES
    )
