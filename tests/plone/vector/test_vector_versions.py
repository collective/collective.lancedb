"""Vector and hybrid search use only chunks of the current body version.

Through @lancedb-search on a real site with the real worker and LanceDB:
an edited document leaves vector and hybrid search until its new text is
written and embedded; on one page, the untouched documents keep their
place and excerpts; a document whose row is current but whose chunks are
older is found by its words only; when the versions cannot be read, or the
site has none, vector and hybrid searches are refused with a reason.
"""

from __future__ import annotations

from typing import Any

import pytest
import transaction
from tests.plone.catalog.test_end_to_end import world  # noqa: F401

from .test_worker_to_rest import Flow
from .test_worker_to_rest import flow  # noqa: F401
from .test_worker_to_rest import until_ready

pytestmark = [
    pytest.mark.plone,
    pytest.mark.lancedb,
    pytest.mark.filterwarnings(
        "ignore:Use method is_structural_folder:DeprecationWarning"
    ),
]

EDITED = "doc05"
UNTOUCHED = "doc06"
NEW_TEXT = "doc05 lighthouse schedule"


def edit(flow: Flow, name: str, title: str) -> None:  # noqa: F811
    transaction.begin()
    document = flow.portal[name]
    document.title = title
    document.reindexObject()
    transaction.commit()


def page(flow: Flow, text: str, mode: str) -> dict[str, Any]:  # noqa: F811
    code, found = flow.rest(text, mode, b_size=25)
    assert code == 200, found
    return {flow.ids({"items": [item]})[0]: item["snippet"] for item in found["items"]}


def drain(flow: Flow, limit: int = 40) -> None:  # noqa: F811
    for _ in range(limit):
        flow.tick()


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_an_edit_leaves_vector_search_until_embedded(
    flow: Flow,  # noqa: F811
    mode: str,
) -> None:
    """G1."""
    until_ready(flow)
    assert EDITED in page(flow, "harbor opening", mode)
    edit(flow, EDITED, NEW_TEXT)
    # Committed, before the worker: the chunks hold the older body.
    assert EDITED not in page(flow, "harbor opening", mode)
    assert EDITED not in page(flow, "lighthouse schedule", mode)
    drain(flow)
    found = page(flow, "lighthouse schedule", mode)
    assert EDITED in found
    snippet = found[EDITED]
    assert snippet is not None and "lighthouse" in snippet["text"]


@pytest.mark.parametrize("mode", ["keyword", "vector", "hybrid"])
def test_untouched_documents_keep_their_excerpts_beside_an_edited_one(
    flow: Flow,  # noqa: F811
    mode: str,
) -> None:
    """G2, first half: one page, one document edited and not yet written."""
    until_ready(flow)
    edit(flow, EDITED, NEW_TEXT)
    found = page(flow, "harbor opening", mode)
    assert EDITED not in found
    assert UNTOUCHED in found
    assert found[UNTOUCHED] is not None
    assert "harbor" in found[UNTOUCHED]["text"]


def test_a_current_row_with_older_chunks_is_found_by_its_words_only(
    flow: Flow,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G2, second half: the row is written, the chunks are not."""
    until_ready(flow)
    # The new text cannot be embedded: the worker writes the row of the
    # edit, and the document's chunks keep the older body's version.
    real = flow.model.embed_passages

    def refusing(texts: Any) -> Any:
        if any("lighthouse" in text for text in texts):
            raise RuntimeError("cannot embed")
        return real(texts)

    monkeypatch.setattr(flow.model, "embed_passages", refusing)
    edit(flow, EDITED, NEW_TEXT)
    drain(flow, 10)
    keyword = page(flow, "lighthouse", "keyword")
    assert EDITED in keyword
    assert "lighthouse" in keyword[EDITED]["text"]
    assert EDITED not in page(flow, "lighthouse schedule", "vector")
    hybrid = page(flow, "lighthouse", "hybrid")
    # From the keyword side, with the excerpt of the current row.
    assert EDITED in hybrid
    assert hybrid[EDITED] is None or "harbor" not in hybrid[EDITED]["text"]


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("when", ["at_setup", "after_some_rows"])
def test_unreadable_versions_refuse_vector_search(
    flow: Flow,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    when: str,
) -> None:
    """G4: refused with a reason, never a partial answer."""
    from collective.lancedb.security import current
    from collective.lancedb.vector import service

    until_ready(flow)
    real = current.current_versions

    def unreadable(site: Any) -> Any:
        if when == "at_setup":
            raise current.VersionsUnreadable("lost")
        versions = dict(real(site).versions)

        class Lost(dict[str, int]):
            calls = 0

            def get(self, key: str, default: Any = None) -> Any:
                Lost.calls += 1
                if Lost.calls > 3:
                    raise OSError("bucket lost")
                return versions.get(key, default)

        return current.CurrentVersions(versions=Lost(), contract=real(site).contract)

    monkeypatch.setattr(service, "current_versions", unreadable)
    code, found = flow.rest("harbor opening", mode, b_size=25)
    assert code == 503, found
    assert found["error"]["reason"]
    assert "items" not in found or not found["items"]
    monkeypatch.setattr(service, "current_versions", real)
    assert page(flow, "harbor opening", mode)


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_a_conflict_in_the_versions_goes_to_the_retry(
    flow: Flow,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """G4: a conflict is not a refusal: the request is retried."""
    from ZODB.POSException import ConflictError

    from collective.lancedb.search.service import SearchRequest
    from collective.lancedb.search.service import SearchService
    from collective.lancedb.vector import service

    until_ready(flow)

    def conflicting(site: Any) -> Any:
        raise ConflictError()

    monkeypatch.setattr(service, "current_versions", conflicting)
    transaction.begin()
    with pytest.raises(ConflictError):
        SearchService(flow.portal).search(SearchRequest(text="harbor", mode=mode))


@pytest.mark.parametrize("site", ["no_version_tree", "no_outbox"])
def test_a_site_without_versions_shows_nothing(
    flow: Flow,  # noqa: F811
    site: str,
) -> None:
    """G5: rows in the table, and no versions to compare them with."""
    from zope.annotation.interfaces import IAnnotations

    from collective.lancedb.indexing.outbox import OUTBOX_KEY
    from collective.lancedb.indexing.outbox import get_outbox

    until_ready(flow)
    assert page(flow, "harbor opening", "keyword")
    transaction.begin()
    if site == "no_version_tree":
        get_outbox(flow.portal).body_versions = None
    else:
        del IAnnotations(flow.portal)[OUTBOX_KEY]
    transaction.commit()
    for mode in ("keyword", "vector", "hybrid"):
        code, found = flow.rest("harbor opening", mode, b_size=25)
        assert code == 503, found
        assert found["error"]["reason"]
    # Reinstalled and built again (docs/install.md): the documents are back.
    from plone.base.utils import get_installer

    transaction.begin()
    installer = get_installer(flow.portal, flow.portal.REQUEST)
    assert installer.uninstall_product("collective.lancedb")
    assert installer.install_product("collective.lancedb")
    transaction.commit()
    flow.world.tick_until("ready")
    flow.world.drain(limit=60)
    assert UNTOUCHED in page(flow, "harbor opening", "keyword")
