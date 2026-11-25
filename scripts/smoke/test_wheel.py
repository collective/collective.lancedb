"""Install the profile, build the index, search once, uninstall: with the
package installed from its wheel, not from the source tree."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login

from plone import api

#: "Enter the words to search for." in Japanese.
ENTER_JA = (
    "\u691c\u7d22\u8a9e\u3092\u5165\u529b\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
)


def test_the_installed_wheel_runs_a_site(functional: Any, tmp_path: Path) -> None:
    from plone.base.utils import get_installer

    import collective.lancedb
    from collective.lancedb.backend.embedded import EmbeddedBackend
    from collective.lancedb.backend.shared import use_backend
    from collective.lancedb.catalog import build_store
    from collective.lancedb.catalog.build_state import READY
    from collective.lancedb.config import Role
    from collective.lancedb.config import Settings
    from collective.lancedb.config import use_settings
    from collective.lancedb.indexing.plone import PloneSiteSource
    from collective.lancedb.indexing.worker import IndexWorker

    # The package comes from the virtual environment the wheel went into.
    assert Path(collective.lancedb.__file__).is_relative_to(sys.prefix)
    for template in ("status.pt", "search_unavailable.pt"):
        found = Path(collective.lancedb.__file__).parent / "browser" / "templates"
        assert (found / template).is_file(), template

    # The Japanese translation comes with the wheel (a built .mo), without
    # the environment variable that makes zope.i18n compile .po files.
    import os

    from zope.i18n import translate
    from zope.i18n.config import COMPILE_MO_FILES_KEY

    from collective.lancedb.browser.search import ENTER_WORDS

    assert not os.environ.get(COMPILE_MO_FILES_KEY)
    locales = Path(collective.lancedb.__file__).parent / "locales"
    assert (locales / "ja" / "LC_MESSAGES" / "collective.lancedb.mo").is_file()
    assert translate(ENTER_WORDS, target_language="ja") == ENTER_JA

    portal = functional["portal"]
    login(functional["app"], SITE_OWNER_NAME)
    uri = tmp_path / "lancedb"
    settings = Settings(role=Role.WRITER, uri=uri, client_home=tmp_path)
    backend = EmbeddedBackend(uri)
    with use_settings(settings), use_backend(backend):
        installer = get_installer(portal, functional["request"])
        installer.install_product("collective.lancedb")
        catalog = portal.portal_catalog
        assert catalog._catalog.indexes["SearchableText"].meta_type != "ZCTextIndex"
        api.content.create(
            container=portal, type="Document", id="doc", title="kumquat smoke"
        )
        transaction.commit()

        worker = IndexWorker(
            functional["zodbDB"],
            PloneSiteSource(),
            settings,
            backend_for=lambda root: backend,
        )
        for _ in range(40):
            worker.tick()
            transaction.begin()
            marker = build_store.load(portal)
            if getattr(marker, "state", None) == READY:
                break
        assert getattr(build_store.load(portal), "state", None) == READY
        for _ in range(10):
            if not worker.tick():
                break
        transaction.begin()
        assert [b.getId for b in catalog(SearchableText="kumquat")] == ["doc"]

        # The status page renders from the installed templates.
        from zope.interface import alsoProvides

        from collective.lancedb.interfaces import ICollectiveLancedbLayer

        alsoProvides(functional["request"], ICollectiveLancedbLayer)
        view = portal.restrictedTraverse("@@lancedb-status")
        assert "lancedb" in view()

        installer.uninstall_product("collective.lancedb")
        transaction.commit()
        index = catalog._catalog.indexes["SearchableText"]
        assert index.meta_type == "ZCTextIndex"
    backend.close()
